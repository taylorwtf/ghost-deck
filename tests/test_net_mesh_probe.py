"""Offline unit tests for deck/lab/net_mesh_probe/ (Stage 1, Stage 2, teardown, non-interference)."""

from __future__ import annotations

import errno
import http.client
import http.server
import json
import os
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab import net_mesh_probe, runtime
from deck.lab.net_mesh_probe import (
    capabilities,
    htb_qos,
    non_interference,
    peer_server,
    probe,
    teardown,
    wireguard,
)


def _build_genl_family_reply(family_name: str, family_id: int) -> bytes:
    """Build a valid Linux Generic Netlink CTRL_CMD_NEWFAMILY reply for parser testing."""
    name_bytes = family_name.encode("ascii") + b"\x00"
    nla_id = struct.pack("=HHH", 6, capabilities.CTRL_ATTR_FAMILY_ID, family_id) + b"\x00\x00"
    nla_name_len = 4 + len(name_bytes)
    nla_name_pad = ((nla_name_len + 3) & ~3) - nla_name_len
    nla_name = (
        struct.pack("=HH", nla_name_len, capabilities.CTRL_ATTR_FAMILY_NAME)
        + name_bytes
        + (b"\x00" * nla_name_pad)
    )
    genlhdr = struct.pack("=BBH", 1, 1, 0)
    total = 16 + len(genlhdr) + len(nla_id) + len(nla_name)
    nlhdr = struct.pack("=IHHII", total, capabilities.GENL_ID_CTRL, 0, 1, 0)
    return nlhdr + genlhdr + nla_id + nla_name


def _build_nlmsg_error(posix_errno: int) -> bytes:
    payload = struct.pack("=i", -abs(posix_errno)) + (b"\x00" * 16)
    nlhdr = struct.pack("=IHHII", 16 + len(payload), capabilities.NLMSG_ERROR, 0, 1, 0)
    return nlhdr + payload


class _RawTcpServer:
    """Minimal loopback raw-TCP server for scripted malformed HTTP responses."""

    def __init__(self, responder: Callable[[int], bytes]) -> None:
        self._responder = responder
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self._sock.settimeout(0.1)
        self.port: int = self._sock.getsockname()[1]
        self.connections: int = 0
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            idx = self.connections
            self.connections += 1
            try:
                conn.settimeout(0.2)
                try:
                    conn.recv(4096)
                except OSError:
                    pass
                payload = self._responder(idx)
                if payload:
                    conn.sendall(payload)
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)

    def __enter__(self) -> "_RawTcpServer":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()


class TestStage1Capabilities(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="net_mesh_s1_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_default_runtime_paths_under_data_local_lab(self) -> None:
        for label, val in (
            ("DEFAULT_RUNTIME_DIR", net_mesh_probe.DEFAULT_RUNTIME_DIR),
            ("DEFAULT_LOCKFILE", net_mesh_probe.DEFAULT_LOCKFILE),
            ("DEFAULT_REPORT_PATH", net_mesh_probe.DEFAULT_REPORT_PATH),
            ("DEFAULT_JSONL_PATH", net_mesh_probe.DEFAULT_JSONL_PATH),
            ("DEFAULT_KEY_DIR", net_mesh_probe.DEFAULT_KEY_DIR),
        ):
            self.assertTrue(
                val.startswith("/data/local/lab/net_mesh_probe"),
                f"{label} should live under /data/local/lab/net_mesh_probe, got {val!r}",
            )

    def test_tun_probe_absent_regular_file_and_symlink_report_standby(self) -> None:
        missing = os.path.join(self.tmpdir, "missing_tun")
        res_missing = capabilities.probe_tun_device(missing)
        self.assertFalse(res_missing["available"])
        self.assertEqual(res_missing["status"], "STANDBY")
        self.assertEqual(res_missing["reason"], net_mesh_probe.STANDBY_TUN_ABSENT)

        reg = os.path.join(self.tmpdir, "fake_tun")
        with open(reg, "w", encoding="utf-8") as fh:
            fh.write("not a char dev")
        res_reg = capabilities.probe_tun_device(reg)
        self.assertFalse(res_reg["available"])
        self.assertEqual(res_reg["status"], "STANDBY")
        self.assertEqual(res_reg["reason"], net_mesh_probe.STANDBY_TUN_INVALID_NODE)

        sym = os.path.join(self.tmpdir, "sym_tun")
        os.symlink(reg, sym)
        res_sym = capabilities.probe_tun_device(sym)
        self.assertFalse(res_sym["available"])
        self.assertEqual(res_sym["reason"], net_mesh_probe.STANDBY_TUN_INVALID_NODE)

    def test_wireguard_netlink_request_and_response_parsing(self) -> None:
        req = capabilities.build_genl_getfamily_request("wireguard", seq=7, pid=0)
        self.assertGreaterEqual(len(req), 20)
        nl_len, nl_type, _, nl_seq, _ = struct.unpack_from("=IHHII", req, 0)
        self.assertEqual(nl_len, len(req))
        self.assertEqual(nl_type, capabilities.GENL_ID_CTRL)
        self.assertEqual(nl_seq, 7)

        ok_reply = _build_genl_family_reply("wireguard", 29)
        parsed_ok = capabilities.parse_genl_getfamily_response(ok_reply)
        self.assertTrue(parsed_ok["available"])
        self.assertEqual(parsed_ok["status"], "OK")
        self.assertEqual(parsed_ok["family_id"], 29)
        self.assertEqual(parsed_ok["family_name"], "wireguard")

        enoent_reply = _build_nlmsg_error(errno.ENOENT)
        parsed_absent = capabilities.parse_genl_getfamily_response(enoent_reply)
        self.assertFalse(parsed_absent["available"])
        self.assertEqual(parsed_absent["status"], "STANDBY")
        self.assertEqual(parsed_absent["reason"], net_mesh_probe.STANDBY_WG_NETLINK_ABSENT)

        eperm_reply = _build_nlmsg_error(errno.EPERM)
        parsed_perm = capabilities.parse_genl_getfamily_response(eperm_reply)
        self.assertFalse(parsed_perm["available"])
        self.assertEqual(parsed_perm["reason"], net_mesh_probe.STANDBY_PERMISSION_DENIED)

    def test_parse_ip_rules_routes_and_tc_qdiscs(self) -> None:
        rules_out = (
            "0:\tfrom all lookup local\n"
            "10000:\tfrom all fwmark 0xc0000/0xd0000 lookup legacy_system\n"
            "15000:\tfrom all fwmark 0x0/0x10000 lookup wlan0\n"
        )
        rules = capabilities.parse_ip_rules(rules_out)
        self.assertEqual(len(rules), 3)
        self.assertEqual(rules[0]["priority"], 0)
        self.assertEqual(rules[0]["table"], "local")
        self.assertEqual(rules[2]["table"], "wlan0")

        routes_out = (
            "default via 192.168.1.1 dev wlan0 table wlan0 proto static\n"
            "10.77.77.0/24 dev rndis0 proto kernel scope link src 10.77.77.2\n"
        )
        routes = capabilities.parse_ip_routes(routes_out)
        self.assertEqual(len(routes), 2)
        self.assertEqual(routes[0]["dev"], "wlan0")
        self.assertEqual(routes[0]["table"], "wlan0")
        self.assertEqual(routes[1]["dev"], "rndis0")
        self.assertEqual(routes[1]["table"], "main")

        qdisc_out = (
            "qdisc noqueue 0: dev lo root refcnt 2\n"
            "qdisc mq 0: dev wlan0 root\n"
            "qdisc pfifo_fast 0: dev rndis0 root refcnt 2 bands 3 priomap 1 2 2 2 1 2 0 0 1 1 1 1 1 1 1 1\n"
            "qdisc htb 1: dev wg-lab0 root refcnt 2 r2q 10 default 0x20\n"
        )
        qdiscs = capabilities.parse_tc_qdiscs(qdisc_out)
        self.assertEqual(len(qdiscs), 4)
        self.assertEqual(qdiscs[2]["kind"], "pfifo_fast")
        self.assertEqual(qdiscs[2]["dev"], "rndis0")
        self.assertTrue(qdiscs[2]["root"])
        self.assertEqual(qdiscs[3]["kind"], "htb")
        self.assertEqual(qdiscs[3]["handle"], "1:")

    def test_stage1_standby_when_binaries_or_tun_missing(self) -> None:
        def fake_which(name: str) -> Optional[str]:
            return "/sbin/ip" if name == "ip" else None

        def fake_run(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
            if cmd[1:] == ["-V"]:
                return 0, "ip utility, iproute2-5.15.0", ""
            if cmd[1:] == ["rule", "show"]:
                return 0, "0:\tfrom all lookup local\n", ""
            if cmd[1:3] == ["route", "show"]:
                return 0, "10.77.77.0/24 dev rndis0\n", ""
            if cmd[1:] == ["link", "show", "type", "bridge"]:
                return 0, "", ""
            return 1, "", "unexpected"

        res = capabilities.run_stage1_capabilities(
            tun_path=os.path.join(self.tmpdir, "no_tun"),
            which_fn=fake_which,
            run_cmd=fake_run,
            netlink_probe_fn=lambda: {
                "available": False,
                "status": "STANDBY",
                "reason": net_mesh_probe.STANDBY_WG_NETLINK_ABSENT,
                "family_id": None,
                "family_name": None,
                "detail": "absent",
            },
            sys_bridge_path=os.path.join(self.tmpdir, "no_sys_bridge"),
        )
        self.assertEqual(res["status"], "STANDBY")
        self.assertTrue(res["read_only"])
        self.assertIn(net_mesh_probe.STANDBY_TUN_ABSENT, res["standby_reasons"])
        self.assertIn(net_mesh_probe.STANDBY_WG_NETLINK_ABSENT, res["standby_reasons"])
        self.assertTrue(
            any(r.startswith(net_mesh_probe.STANDBY_BINARY_MISSING) for r in res["standby_reasons"])
        )
        self.assertEqual(res["binaries"]["missing"], ["tc", "wg", "bridge"])


class TestStage2GatingAndLockContention(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="net_mesh_s2_")
        self.env_base = {runtime.ENV_RUNTIME_ROOT: self.tmpdir}

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_stage2_requires_both_env_var_and_cli_flag_and_valid_duration(self) -> None:
        wg_called = False

        def fail_wg(**_kwargs: Any) -> Dict[str, Any]:
            nonlocal wg_called
            wg_called = True
            return {}

        # Case 1: --stage2-active without env var -> STANDBY_OPT_IN_REQUIRED
        cfg1 = probe.ProbeConfig(stage2_active=True, duration_s=30, enable_watchdog=False)
        res1 = probe.run_probe(
            cfg1,
            env=self.env_base,
            which_fn=lambda _: None,
            netlink_probe_fn=lambda: {
                "available": False,
                "status": "STANDBY",
                "reason": net_mesh_probe.STANDBY_WG_NETLINK_ABSENT,
                "family_id": None,
                "family_name": None,
                "detail": "absent",
            },
            wg_runner=fail_wg,
        )
        self.assertFalse(wg_called)
        self.assertEqual(res1["status"], "STANDBY")
        self.assertEqual(res1["reason"], net_mesh_probe.STANDBY_OPT_IN_REQUIRED)
        self.assertFalse(res1["stage2"]["executed"])

        # Case 2: env var set without --stage2-active -> Stage 2 skipped
        env_with_opt = dict(self.env_base)
        env_with_opt[net_mesh_probe.ENV_OPT_IN] = "1"
        cfg2 = probe.ProbeConfig(stage2_active=False, duration_s=30, enable_watchdog=False)
        res2 = probe.run_probe(
            cfg2,
            env=env_with_opt,
            which_fn=lambda _: None,
            netlink_probe_fn=lambda: {
                "available": False,
                "status": "STANDBY",
                "reason": net_mesh_probe.STANDBY_WG_NETLINK_ABSENT,
                "family_id": None,
                "family_name": None,
                "detail": "absent",
            },
            wg_runner=fail_wg,
        )
        self.assertFalse(wg_called)
        self.assertFalse(res2["stage2"]["executed"])
        self.assertEqual(res2["stage2"]["reason"], net_mesh_probe.STANDBY_STAGE2_FLAG_REQUIRED)

        # Case 3: duration > 300 rejected
        cfg3 = probe.ProbeConfig(stage2_active=True, duration_s=301, enable_watchdog=False)
        res3 = probe.run_probe(cfg3, env=env_with_opt, wg_runner=fail_wg)
        self.assertFalse(wg_called)
        self.assertEqual(res3["status"], "STANDBY")
        self.assertTrue(res3["reason"].startswith(net_mesh_probe.STANDBY_INVALID_DURATION))

        # Case 4: duration <= 0 rejected
        cfg4 = probe.ProbeConfig(stage2_active=True, duration_s=0, enable_watchdog=False)
        res4 = probe.run_probe(cfg4, env=env_with_opt, wg_runner=fail_wg)
        self.assertFalse(wg_called)
        self.assertTrue(res4["reason"].startswith(net_mesh_probe.STANDBY_INVALID_DURATION))

    def test_lock_contention_skips_stage2_and_logs_standby_jsonl(self) -> None:
        lockfile = os.path.join(self.tmpdir, "net_mesh_probe", "net_mesh_probe.lock")
        jsonl_path = os.path.join(self.tmpdir, "net_mesh_probe", "net_mesh_probe.jsonl")
        report_path = os.path.join(self.tmpdir, "net_mesh_probe", "net_mesh_probe_report.json")
        env_with_opt = {
            runtime.ENV_RUNTIME_ROOT: self.tmpdir,
            net_mesh_probe.ENV_OPT_IN: "1",
        }
        mutated = False

        def fail_wg(**_kwargs: Any) -> Dict[str, Any]:
            nonlocal mutated
            mutated = True
            return {}

        with runtime.LabInstanceLock(lockfile):
            cfg = probe.ProbeConfig(
                stage2_active=True,
                duration_s=30,
                lockfile=lockfile,
                jsonl_path=jsonl_path,
                report_path=report_path,
                enable_watchdog=False,
            )
            res = probe.run_probe(cfg, env=env_with_opt, wg_runner=fail_wg)

        self.assertFalse(mutated)
        self.assertEqual(res["status"], "STANDBY")
        self.assertEqual(res["reason"], runtime.STANDBY_LOCK_CONTENDED)
        self.assertFalse(res["stage2"]["executed"])
        self.assertFalse(os.path.exists(jsonl_path))
        self.assertFalse(os.path.exists(report_path))

        # Pre-existing JSONL and report files must also remain untouched on contention.
        sentinel_jsonl = json.dumps({"status": "VERIFIED", "reason": "OK"}) + "\n"
        sentinel_report = json.dumps({"status": "VERIFIED", "reason": "OK"}, indent=2) + "\n"
        with open(jsonl_path, "w", encoding="utf-8") as fh:
            fh.write(sentinel_jsonl)
        with open(report_path, "w", encoding="utf-8") as fh:
            fh.write(sentinel_report)

        with runtime.LabInstanceLock(lockfile):
            res2 = probe.run_probe(cfg, env=env_with_opt, wg_runner=fail_wg)

        self.assertEqual(res2["status"], "STANDBY")
        self.assertEqual(res2["reason"], runtime.STANDBY_LOCK_CONTENDED)
        with open(jsonl_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), sentinel_jsonl)
        with open(report_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), sentinel_report)

    def test_invalid_duration_and_peer_flags_skip_disk_writes_under_held_lock(self) -> None:
        lockfile = os.path.join(self.tmpdir, "net_mesh_probe", "net_mesh_probe.lock")
        jsonl_path = os.path.join(self.tmpdir, "net_mesh_probe", "net_mesh_probe.jsonl")
        report_path = os.path.join(self.tmpdir, "net_mesh_probe", "net_mesh_probe_report.json")
        env_with_opt = {
            runtime.ENV_RUNTIME_ROOT: self.tmpdir,
            net_mesh_probe.ENV_OPT_IN: "1",
        }
        wg_called = False

        def fail_wg(**_kwargs: Any) -> Dict[str, Any]:
            nonlocal wg_called
            wg_called = True
            return {}

        cases = [
            (
                "duration_zero",
                probe.ProbeConfig(
                    stage2_active=True,
                    duration_s=0,
                    lockfile=lockfile,
                    jsonl_path=jsonl_path,
                    report_path=report_path,
                    enable_watchdog=False,
                ),
                net_mesh_probe.STANDBY_INVALID_DURATION,
            ),
            (
                "duration_over_max",
                probe.ProbeConfig(
                    stage2_active=True,
                    duration_s=301,
                    lockfile=lockfile,
                    jsonl_path=jsonl_path,
                    report_path=report_path,
                    enable_watchdog=False,
                ),
                net_mesh_probe.STANDBY_INVALID_DURATION,
            ),
            (
                "partial_peer_flags",
                probe.ProbeConfig(
                    stage2_active=True,
                    duration_s=30,
                    peer_endpoint="192.168.1.50:51820",
                    peer_public_key="cGVlcnB1Yg==",
                    wg_private_key_file="   ",
                    lockfile=lockfile,
                    jsonl_path=jsonl_path,
                    report_path=report_path,
                    enable_watchdog=False,
                ),
                net_mesh_probe.STANDBY_INVALID_PEER_CONFIG,
            ),
        ]

        # Verify absent files are not created under a held lock.
        with runtime.LabInstanceLock(lockfile):
            for label, cfg, expected_prefix in cases:
                res = probe.run_probe(cfg, env=env_with_opt, wg_runner=fail_wg)
                self.assertEqual(res["status"], "STANDBY", label)
                self.assertTrue(res["reason"].startswith(expected_prefix), label)
                self.assertFalse(res["stage2"]["executed"], label)
                self.assertFalse(os.path.exists(jsonl_path), label)
                self.assertFalse(os.path.exists(report_path), label)

        # Verify pre-existing files are not modified under a held lock.
        sentinel_jsonl = json.dumps({"status": "VERIFIED", "reason": "OK"}) + "\n"
        sentinel_report = json.dumps({"status": "VERIFIED", "reason": "OK"}, indent=2) + "\n"
        with open(jsonl_path, "w", encoding="utf-8") as fh:
            fh.write(sentinel_jsonl)
        with open(report_path, "w", encoding="utf-8") as fh:
            fh.write(sentinel_report)

        with runtime.LabInstanceLock(lockfile):
            for label, cfg, expected_prefix in cases:
                res = probe.run_probe(cfg, env=env_with_opt, wg_runner=fail_wg)
                self.assertEqual(res["status"], "STANDBY", label)
                self.assertTrue(res["reason"].startswith(expected_prefix), label)
                with open(jsonl_path, "r", encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), sentinel_jsonl, label)
                with open(report_path, "r", encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), sentinel_report, label)

        self.assertFalse(wg_called)

    def test_stage1_and_unopted_runs_preserve_default_report_and_honor_explicit_report(self) -> None:
        runtime_dir = os.path.join(self.tmpdir, "net_mesh_probe")
        os.makedirs(runtime_dir, exist_ok=True)
        default_report_path = os.path.join(runtime_dir, "net_mesh_probe_report.json")
        default_jsonl_path = os.path.join(runtime_dir, "net_mesh_probe.jsonl")
        prior_verified = {
            "module": net_mesh_probe.MODULE_NAME,
            "status": "VERIFIED",
            "reason": "OK",
            "stage2": {"status": "VERIFIED", "executed": True},
        }
        prior_verified_text = json.dumps(prior_verified, indent=2, sort_keys=True) + "\n"
        with open(default_report_path, "w", encoding="utf-8") as fh:
            fh.write(prior_verified_text)

        def fake_netlink() -> Dict[str, Any]:
            return {
                "available": False,
                "status": "STANDBY",
                "reason": net_mesh_probe.STANDBY_WG_NETLINK_ABSENT,
                "family_id": None,
                "family_name": None,
                "detail": "absent",
            }

        # 1. Stage 1 without explicit --report preserves default VERIFIED report and logs JSONL.
        env_with_opt = {
            runtime.ENV_RUNTIME_ROOT: self.tmpdir,
            net_mesh_probe.ENV_OPT_IN: "1",
        }
        cfg_s1_default = probe.ProbeConfig(stage2_active=False, duration_s=30, enable_watchdog=False)
        res_s1_default = probe.run_probe(
            cfg_s1_default,
            env=env_with_opt,
            which_fn=lambda _: None,
            netlink_probe_fn=fake_netlink,
        )
        self.assertFalse(res_s1_default["stage2"]["executed"])
        self.assertEqual(
            res_s1_default["stage2"]["reason"],
            net_mesh_probe.STANDBY_STAGE2_FLAG_REQUIRED,
        )
        with open(default_report_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), prior_verified_text)
        with open(default_jsonl_path, "r", encoding="utf-8") as fh:
            lines = [json.loads(line) for line in fh if line.strip()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["stage2"]["reason"], net_mesh_probe.STANDBY_STAGE2_FLAG_REQUIRED)

        # 2. Un-opted-in Stage 2 without explicit --report preserves default VERIFIED report and logs JSONL.
        cfg_unopt_default = probe.ProbeConfig(stage2_active=True, duration_s=30, enable_watchdog=False)
        res_unopt_default = probe.run_probe(
            cfg_unopt_default,
            env=self.env_base,
            which_fn=lambda _: None,
            netlink_probe_fn=fake_netlink,
        )
        self.assertEqual(res_unopt_default["status"], "STANDBY")
        self.assertEqual(res_unopt_default["reason"], net_mesh_probe.STANDBY_OPT_IN_REQUIRED)
        with open(default_report_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), prior_verified_text)
        with open(default_jsonl_path, "r", encoding="utf-8") as fh:
            lines = [json.loads(line) for line in fh if line.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[1]["reason"], net_mesh_probe.STANDBY_OPT_IN_REQUIRED)

        # 3. Stage 1 with explicit --report writes to that path while preserving default report.
        explicit_s1_report = os.path.join(self.tmpdir, "explicit_stage1_report.json")
        cfg_s1_explicit = probe.ProbeConfig(
            stage2_active=False,
            duration_s=30,
            report_path=explicit_s1_report,
            enable_watchdog=False,
        )
        probe.run_probe(
            cfg_s1_explicit,
            env=env_with_opt,
            which_fn=lambda _: None,
            netlink_probe_fn=fake_netlink,
        )
        self.assertTrue(os.path.exists(explicit_s1_report))
        with open(explicit_s1_report, "r", encoding="utf-8") as fh:
            s1_written = json.load(fh)
        self.assertEqual(s1_written["stage2"]["reason"], net_mesh_probe.STANDBY_STAGE2_FLAG_REQUIRED)
        with open(default_report_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), prior_verified_text)

        # 4. Un-opted-in Stage 2 with explicit --report writes to that path while preserving default report.
        explicit_unopt_report = os.path.join(self.tmpdir, "explicit_unopt_report.json")
        cfg_unopt_explicit = probe.ProbeConfig(
            stage2_active=True,
            duration_s=30,
            report_path=explicit_unopt_report,
            enable_watchdog=False,
        )
        probe.run_probe(
            cfg_unopt_explicit,
            env=self.env_base,
            which_fn=lambda _: None,
            netlink_probe_fn=fake_netlink,
        )
        self.assertTrue(os.path.exists(explicit_unopt_report))
        with open(explicit_unopt_report, "r", encoding="utf-8") as fh:
            unopt_written = json.load(fh)
        self.assertEqual(unopt_written["status"], "STANDBY")
        self.assertEqual(unopt_written["reason"], net_mesh_probe.STANDBY_OPT_IN_REQUIRED)
        with open(default_report_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), prior_verified_text)


class TestWireGuardAndHtbLogic(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="net_mesh_wgh_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_parse_wg_dump(self) -> None:
        sample = (
            "privkey\tlocalpub=\t51820\toff\n"
            "peerpub=\t(none)\t127.0.0.1:51821\t10.99.77.2/32\t1734567890\t296\t412\toff\n"
        )
        parsed = wireguard.parse_wg_dump(sample)
        self.assertEqual(parsed["interface"]["listen_port"], 51820)
        self.assertEqual(len(parsed["peers"]), 1)
        peer = parsed["peers"][0]
        self.assertEqual(peer["endpoint"], "127.0.0.1:51821")
        self.assertEqual(peer["latest_handshake_epoch"], 1734567890)
        self.assertEqual(peer["rx_bytes"], 296)
        self.assertEqual(peer["tx_bytes"], 412)

    def test_wireguard_stage2_key_permissions_and_verified_handshake(self) -> None:
        seen_cmds: List[List[str]] = []
        key_dir = os.path.join(self.tmpdir, "keys")

        def fake_which(name: str) -> Optional[str]:
            return f"/usr/bin/{name}" if name in ("ip", "wg") else None

        def fake_run(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
            seen_cmds.append(list(cmd))
            if cmd[1:] == ["genkey"]:
                return 0, "cHJpdmF0ZWtleWJhc2U2NGZvcnRlc3Rpbmdvbmx5MTIz=\n", ""
            if cmd[1:4] == ["show", "wg-lab0", "dump"]:
                return (
                    0,
                    "priv\tlocalpub\t51820\toff\n"
                    "peerpub\t(none)\t127.0.0.1:51821\t10.99.77.2/32\t1734567890\t148\t220\toff\n",
                    "",
                )
            return 0, "", ""

        def fake_pubkey(_wg: str, _priv: str) -> Tuple[int, str, str]:
            return 0, "cHVibGlja2V5YmFzZTY0Zm9ydGVzdGluZ29ubHkxMjM=\n", ""

        registered_ifaces: List[str] = []
        registered_netns: List[str] = []
        registered_files: List[str] = []
        expected_ns = wireguard.default_peer_netns_name()

        res = wireguard.run_wireguard_stage2(
            key_dir=key_dir,
            handshake_timeout_s=1.0,
            which_fn=fake_which,
            run_cmd=fake_run,
            pubkey_runner=fake_pubkey,
            udp_probe_fn=lambda _ip, _port, _payload: None,
            registered_interfaces=registered_ifaces,
            registered_netns=registered_netns,
            registered_files=registered_files,
        )
        self.assertEqual(res["status"], "VERIFIED")
        self.assertTrue(res["handshake_verified"])
        self.assertEqual(res["rx_bytes"], 148)
        self.assertEqual(res["tx_bytes"], 220)
        self.assertEqual(res["created_interfaces"], ["wg-lab0", "wg-lab1"])
        self.assertEqual(res["created_netns"], [expected_ns])
        self.assertEqual(res["peer_netns"], expected_ns)
        self.assertEqual(registered_netns, [expected_ns])

        # Verify loopback peer netns isolation command sequence.
        self.assertIn(["/usr/bin/ip", "netns", "add", expected_ns], seen_cmds)
        create_wg1_idx = seen_cmds.index(
            ["/usr/bin/ip", "link", "add", "dev", "wg-lab1", "type", "wireguard"]
        )
        move_wg1_idx = seen_cmds.index(
            ["/usr/bin/ip", "link", "set", "wg-lab1", "netns", expected_ns]
        )
        addr_wg1_idx = seen_cmds.index(
            [
                "/usr/bin/ip",
                "netns",
                "exec",
                expected_ns,
                "/usr/bin/ip",
                "addr",
                "add",
                "10.99.77.2/30",
                "dev",
                "wg-lab1",
            ]
        )
        cfg_wg1_cmds = [
            c
            for c in seen_cmds
            if c[:6] == ["/usr/bin/ip", "netns", "exec", expected_ns, "/usr/bin/wg", "set"]
            and c[6] == "wg-lab1"
        ]
        self.assertEqual(len(cfg_wg1_cmds), 1)
        cfg_wg1_idx = seen_cmds.index(cfg_wg1_cmds[0])
        up_wg1_idx = seen_cmds.index(
            [
                "/usr/bin/ip",
                "netns",
                "exec",
                expected_ns,
                "/usr/bin/ip",
                "link",
                "set",
                "up",
                "dev",
                "wg-lab1",
            ]
        )
        self.assertLess(create_wg1_idx, move_wg1_idx)
        self.assertLess(move_wg1_idx, addr_wg1_idx)
        self.assertLess(addr_wg1_idx, cfg_wg1_idx)
        self.assertLess(cfg_wg1_idx, up_wg1_idx)

        # Verify teardown deletes the peer namespace before residual interfaces.
        td_plan = teardown.TeardownPlan(
            wg_interfaces=list(registered_ifaces),
            wg_netns=list(registered_netns),
            ephemeral_files=list(registered_files),
            ip_path="/usr/bin/ip",
        )
        td_cmds = teardown.build_teardown_commands(td_plan)
        self.assertEqual(
            td_cmds,
            [
                ["/usr/bin/ip", "netns", "del", expected_ns],
                ["/usr/bin/ip", "link", "del", "dev", "wg-lab0"],
                ["/usr/bin/ip", "link", "del", "dev", "wg-lab1"],
            ],
        )

        # Verify 0600 permissions on ephemeral private key files.
        for key_path in res["key_files"]:
            self.assertTrue(os.path.exists(key_path))
            mode = stat.S_IMODE(os.lstat(key_path).st_mode)
            self.assertEqual(mode, 0o600)

        # Ensure zero forbidden kernel features (veth, vxlan, nft, modprobe).
        flat = " ".join(" ".join(c) for c in seen_cmds).lower()
        for forbidden in ("veth", "vxlan", "nft", "modprobe", "insmod"):
            self.assertNotIn(forbidden, flat)

    def test_wireguard_stage2_netns_unavailable_returns_standby(self) -> None:
        key_dir = os.path.join(self.tmpdir, "keys_no_netns")

        def fake_which(name: str) -> Optional[str]:
            return f"/usr/bin/{name}" if name in ("ip", "wg") else None

        def fake_pubkey(_wg: str, _priv: str) -> Tuple[int, str, str]:
            return 0, "cHVibGlja2V5YmFzZTY0Zm9ydGVzdGluZ29ubHkxMjM=\n", ""

        for err_msg in (
            "Operation not permitted",
            "unshare failed: Function not implemented",
        ):
            seen_cmds: List[List[str]] = []

            def fake_run(
                cmd: Sequence[str], _timeout: float, _err: str = err_msg
            ) -> Tuple[int, str, str]:
                seen_cmds.append(list(cmd))
                if cmd[1:] == ["genkey"]:
                    return 0, "cHJpdmF0ZWtleWJhc2U2NGZvcnRlc3Rpbmdvbmx5MTIz=\n", ""
                if cmd[1:3] == ["netns", "add"]:
                    return 1, "", _err
                return 0, "", ""

            res = wireguard.run_wireguard_stage2(
                key_dir=key_dir,
                handshake_timeout_s=1.0,
                which_fn=fake_which,
                run_cmd=fake_run,
                pubkey_runner=fake_pubkey,
                udp_probe_fn=lambda _ip, _port, _payload: None,
            )
            self.assertEqual(res["status"], "STANDBY")
            self.assertEqual(res["reason"], net_mesh_probe.STANDBY_NETNS_UNAVAILABLE)
            self.assertIn("--peer-endpoint", res["detail"])
            self.assertIn("--peer-public-key", res["detail"])
            self.assertIn("--wg-private-key-file", res["detail"])
            self.assertEqual(res["created_interfaces"], [])
            self.assertEqual(res["created_netns"], [])
            # Should not attempt to create wg interfaces after netns creation fails.
            self.assertFalse(any(c[1:3] == ["link", "add"] for c in seen_cmds))

    def test_wireguard_stage2_remote_peer_with_preregistered_key_file(self) -> None:
        key_dir = os.path.join(self.tmpdir, "keys_remote")
        os.makedirs(key_dir, mode=0o700, exist_ok=True)
        user_key_path = os.path.join(key_dir, "wg-lab0.key")
        user_priv = "cHJlcmVnaXN0ZXJlZHByaXZhdGVrZXlmb3J0ZXN0MTI="
        derived_pub = "ZGVyaXZlZGxvY2FscHVibGlja2V5Zm9ydGVzdDEyMzQ="
        peer_pub = "cGVlcnB1YmxpY2tleWJhc2U2NGZvcnRlc3Rpbmdvbmx5="
        with open(user_key_path, "w", encoding="utf-8") as fh:
            fh.write(user_priv + "\n")
        os.chmod(user_key_path, 0o600)

        seen_cmds: List[List[str]] = []
        seen_pubkey_inputs: List[str] = []

        def fake_which(name: str) -> Optional[str]:
            return f"/usr/bin/{name}" if name in ("ip", "wg") else None

        def fake_run(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
            seen_cmds.append(list(cmd))
            if cmd[1:4] == ["show", "wg-lab0", "dump"]:
                return (
                    0,
                    f"priv\t{derived_pub}\t51820\toff\n"
                    f"{peer_pub}\t(none)\t192.168.1.50:51820\t10.99.77.2/32\t1734567899\t256\t512\toff\n",
                    "",
                )
            return 0, "", ""

        def fake_pubkey(_wg: str, priv: str) -> Tuple[int, str, str]:
            seen_pubkey_inputs.append(priv)
            return 0, derived_pub + "\n", ""

        registered_ifaces: List[str] = []
        registered_netns: List[str] = []
        registered_files: List[str] = []

        res = wireguard.run_wireguard_stage2(
            peer_endpoint="192.168.1.50:51820",
            peer_public_key=peer_pub,
            local_private_key_file=user_key_path,
            key_dir=key_dir,
            handshake_timeout_s=1.0,
            which_fn=fake_which,
            run_cmd=fake_run,
            pubkey_runner=fake_pubkey,
            udp_probe_fn=lambda _ip, _port, _payload: None,
            registered_interfaces=registered_ifaces,
            registered_netns=registered_netns,
            registered_files=registered_files,
        )

        self.assertEqual(res["status"], "VERIFIED")
        self.assertEqual(res["mode"], "remote_peer")
        self.assertEqual(res["local_public_key"], derived_pub)
        self.assertTrue(res["handshake_verified"])
        self.assertEqual(res["peer_endpoint"], "192.168.1.50:51820")
        self.assertEqual(res["created_interfaces"], ["wg-lab0"])
        self.assertEqual(res["created_netns"], [])
        self.assertEqual(res["key_files"], [])
        self.assertEqual(registered_files, [])
        self.assertEqual(seen_pubkey_inputs, [user_priv])

        # wg genkey and netns commands must not be called in remote_peer mode.
        self.assertFalse(any(c[1:] == ["genkey"] for c in seen_cmds))
        self.assertFalse(any(c[1:3] == ["netns", "add"] for c in seen_cmds))

        # wg set must receive the user key file directly as private-key.
        wg_set_cmds = [c for c in seen_cmds if c[:3] == ["/usr/bin/wg", "set", "wg-lab0"]]
        self.assertEqual(len(wg_set_cmds), 1)
        priv_idx = wg_set_cmds[0].index("private-key")
        self.assertEqual(wg_set_cmds[0][priv_idx + 1], user_key_path)

        # User key file remains intact on disk.
        self.assertTrue(os.path.exists(user_key_path))
        with open(user_key_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read().strip(), user_priv)

    def test_wireguard_stage2_rejects_partial_peer_flags_and_whitespace(self) -> None:
        key_dir = os.path.join(self.tmpdir, "keys_partial")
        partial_cases = [
            ("192.168.1.50:51820", None, None),
            (None, "cGVlcnB1Yg==", None),
            (None, None, "/tmp/user.key"),
            ("192.168.1.50:51820", "cGVlcnB1Yg==", None),
            ("192.168.1.50:51820", None, "/tmp/user.key"),
            (None, "cGVlcnB1Yg==", "/tmp/user.key"),
            ("192.168.1.50:51820", "   ", "/tmp/user.key"),
            ("   ", "cGVlcnB1Yg==", "/tmp/user.key"),
            ("192.168.1.50:51820", "cGVlcnB1Yg==", "   "),
        ]
        for ep, pub, key_file in partial_cases:
            ok, reason, _detail = wireguard.validate_remote_peer_config(ep, pub, key_file)
            self.assertFalse(ok, f"Expected partial config ({ep!r}, {pub!r}, {key_file!r}) to fail")
            self.assertEqual(reason, net_mesh_probe.STANDBY_INVALID_PEER_CONFIG)

            seen_cmds: List[List[str]] = []
            res = wireguard.run_wireguard_stage2(
                peer_endpoint=ep,
                peer_public_key=pub,
                local_private_key_file=key_file,
                key_dir=key_dir,
                which_fn=lambda name: f"/usr/bin/{name}" if name in ("ip", "wg") else None,
                run_cmd=lambda cmd, _t: (seen_cmds.append(list(cmd)) or (0, "", "")),
            )
            self.assertEqual(res["status"], "STANDBY")
            self.assertEqual(res["reason"], net_mesh_probe.STANDBY_INVALID_PEER_CONFIG)
            self.assertEqual(seen_cmds, [])

    def test_wireguard_stage2_rejects_unsafe_or_invalid_key_files(self) -> None:
        key_dir = os.path.join(self.tmpdir, "keys_invalid")
        os.makedirs(key_dir, mode=0o700, exist_ok=True)

        missing_path = os.path.join(self.tmpdir, "does_not_exist.key")

        valid_target = os.path.join(self.tmpdir, "real_0600.key")
        with open(valid_target, "w", encoding="utf-8") as fh:
            fh.write("cHJpdmF0ZWtleQ==\n")
        os.chmod(valid_target, 0o600)

        symlink_path = os.path.join(self.tmpdir, "symlink.key")
        os.symlink(valid_target, symlink_path)

        dir_path = os.path.join(self.tmpdir, "dir_as_key")
        os.makedirs(dir_path, mode=0o700)

        world_readable_path = os.path.join(self.tmpdir, "world_readable.key")
        with open(world_readable_path, "w", encoding="utf-8") as fh:
            fh.write("cHJpdmF0ZWtleQ==\n")
        os.chmod(world_readable_path, 0o644)

        group_readable_path = os.path.join(self.tmpdir, "group_readable.key")
        with open(group_readable_path, "w", encoding="utf-8") as fh:
            fh.write("cHJpdmF0ZWtleQ==\n")
        os.chmod(group_readable_path, 0o640)

        bad_key_content_path = os.path.join(self.tmpdir, "bad_content.key")
        with open(bad_key_content_path, "w", encoding="utf-8") as fh:
            fh.write("not-a-valid-wg-key\n")
        os.chmod(bad_key_content_path, 0o600)

        def fake_which(name: str) -> Optional[str]:
            return f"/usr/bin/{name}" if name in ("ip", "wg") else None

        for label, bad_path, pubkey_rc in (
            ("missing", missing_path, 0),
            ("symlink", symlink_path, 0),
            ("directory", dir_path, 0),
            ("world_readable", world_readable_path, 0),
            ("group_readable", group_readable_path, 0),
            ("wg_pubkey_failed", bad_key_content_path, 1),
        ):
            seen_cmds: List[List[str]] = []

            def fake_run(cmd: Sequence[str], _t: float) -> Tuple[int, str, str]:
                seen_cmds.append(list(cmd))
                return 0, "", ""

            def fake_pubkey(_wg: str, _priv: str, _rc: int = pubkey_rc) -> Tuple[int, str, str]:
                if _rc != 0:
                    return _rc, "", "Key is not the correct length or format"
                return 0, "cHVibGlja2V5=\n", ""

            res = wireguard.run_wireguard_stage2(
                peer_endpoint="192.168.1.50:51820",
                peer_public_key="cGVlcnB1Yg==",
                local_private_key_file=bad_path,
                key_dir=key_dir,
                which_fn=fake_which,
                run_cmd=fake_run,
                pubkey_runner=fake_pubkey,
            )
            self.assertEqual(res["status"], "STANDBY", f"case {label} should return STANDBY")
            self.assertEqual(
                res["reason"],
                net_mesh_probe.STANDBY_WG_SETUP_FAILED,
                f"case {label} should return STANDBY_WG_SETUP_FAILED",
            )
            self.assertEqual(res["created_interfaces"], [], f"case {label} must not create wg-lab0")
            self.assertEqual(seen_cmds, [], f"case {label} must fail before invoking ip/wg commands")

    def test_run_probe_rejects_partial_peer_flags_before_lock_or_mutation(self) -> None:
        lockfile = os.path.join(self.tmpdir, "net_mesh_probe", "net_mesh_probe.lock")
        jsonl_path = os.path.join(self.tmpdir, "net_mesh_probe", "net_mesh_probe.jsonl")
        report_path = os.path.join(self.tmpdir, "net_mesh_probe", "net_mesh_probe_report.json")
        env_with_opt = {
            runtime.ENV_RUNTIME_ROOT: self.tmpdir,
            net_mesh_probe.ENV_OPT_IN: "1",
        }
        wg_called = False

        def fail_wg(**_kwargs: Any) -> Dict[str, Any]:
            nonlocal wg_called
            wg_called = True
            return {}

        # Hold lock to verify partial peer config is rejected BEFORE acquiring lock.
        with runtime.LabInstanceLock(lockfile):
            cfg = probe.ProbeConfig(
                stage2_active=True,
                duration_s=30,
                peer_endpoint="192.168.1.50:51820",
                peer_public_key="cGVlcnB1Yg==",
                wg_private_key_file="   ",
                lockfile=lockfile,
                jsonl_path=jsonl_path,
                report_path=report_path,
                enable_watchdog=False,
            )
            res = probe.run_probe(cfg, env=env_with_opt, wg_runner=fail_wg)

        self.assertFalse(wg_called)
        self.assertEqual(res["status"], "STANDBY")
        self.assertEqual(res["reason"], net_mesh_probe.STANDBY_INVALID_PEER_CONFIG)
        self.assertFalse(res["stage2"]["executed"])
        self.assertFalse(os.path.exists(jsonl_path))
        self.assertFalse(os.path.exists(report_path))

    def test_run_probe_remote_peer_teardown_preserves_user_key_in_key_dir(self) -> None:
        key_dir = os.path.join(self.tmpdir, "net_mesh_probe", "keys")
        os.makedirs(key_dir, mode=0o700, exist_ok=True)
        # Place user key at the exact default ephemeral path keys/wg-lab0.key!
        user_key_path = os.path.join(key_dir, "wg-lab0.key")
        user_priv = "dXNlcnByaXZhdGVrZXlzdG9yZWRpbmtleWRpcjEyMzQ="
        derived_pub = "dXNlcnB1YmxpY2tleWRlcml2ZWRmcm9ta2V5MTIzNDU="
        peer_pub = "cmVtb3RlcGVlcnB1YmxpY2tleWJhc2U2NDEyMzQ1Njc="
        with open(user_key_path, "w", encoding="utf-8") as fh:
            fh.write(user_priv + "\n")
        os.chmod(user_key_path, 0o600)

        fake_diag = os.path.join(self.tmpdir, "diag")
        with open(fake_diag, "w", encoding="utf-8") as fh:
            fh.write("diag")

        peer_server_called = False
        seen_htb_args: Dict[str, Any] = {}

        def fake_which(name: str) -> Optional[str]:
            return f"/usr/bin/{name}" if name in ("ip", "tc", "wg", "bridge") else None

        def fake_run(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
            if cmd[1:] == ["-V"]:
                return 0, "ip utility", ""
            if cmd[1:4] == ["show", "wg-lab0", "dump"]:
                return (
                    0,
                    f"priv\t{derived_pub}\t51820\toff\n"
                    f"{peer_pub}\t(none)\t192.168.1.50:51820\t10.99.77.2/32\t1734567900\t320\t640\toff\n",
                    "",
                )
            if cmd[1:4] == ["addr", "show", "dev"]:
                return 0, "inet 10.77.77.2/24 brd 10.77.77.255 scope global rndis0\n", ""
            if cmd[1:3] == ["link", "show"]:
                return 1, "", "does not exist"
            if cmd[1:3] == ["netns", "list"]:
                return 0, "", ""
            return 0, "", ""

        def fake_wg_runner(**kwargs: Any) -> Dict[str, Any]:
            return wireguard.run_wireguard_stage2(
                **kwargs,
                pubkey_runner=lambda _wg, _priv: (0, derived_pub + "\n", ""),
                udp_probe_fn=lambda _ip, _port, _payload: None,
            )

        def fake_peer_server(**_kwargs: Any) -> Dict[str, Any]:
            nonlocal peer_server_called
            peer_server_called = True
            return {"ok": True}

        def fake_htb(**kwargs: Any) -> Dict[str, Any]:
            seen_htb_args.update(kwargs)
            return {"status": "VERIFIED", "reason": "OK"}

        env = {
            runtime.ENV_RUNTIME_ROOT: self.tmpdir,
            net_mesh_probe.ENV_OPT_IN: "1",
        }
        cfg = probe.ProbeConfig(
            stage2_active=True,
            duration_s=10,
            peer_endpoint="192.168.1.50:51820",
            peer_public_key=peer_pub,
            wg_private_key_file=user_key_path,
            key_dir=key_dir,
            diag_path=fake_diag,
            install_signals=False,
            enable_watchdog=False,
        )
        report = probe.run_probe(
            cfg,
            env=env,
            which_fn=fake_which,
            run_cmd=fake_run,
            netlink_probe_fn=lambda: {
                "available": True,
                "status": "OK",
                "reason": "OK",
                "family_id": 29,
                "family_name": "wireguard",
                "detail": "ok",
            },
            deck_probe_fn=lambda **_kw: {"healthy": True, "http_status": 200},
            wg_runner=fake_wg_runner,
            htb_runner=fake_htb,
            peer_server_starter=fake_peer_server,
        )

        self.assertEqual(report["status"], "VERIFIED")
        self.assertEqual(report["stage2"]["wireguard"]["mode"], "remote_peer")
        self.assertEqual(report["stage2"]["wireguard"]["local_public_key"], derived_pub)
        self.assertFalse(peer_server_called)
        self.assertIsNone(seen_htb_args.get("bulk_url"))
        self.assertTrue(report["teardown"]["verification"]["clean"])
        self.assertEqual(report["teardown"]["removed_files"], [])
        # User key file inside key_dir must still exist untouched with 0600 permissions.
        self.assertTrue(os.path.exists(user_key_path))
        self.assertEqual(stat.S_IMODE(os.lstat(user_key_path).st_mode), 0o600)
        with open(user_key_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read().strip(), user_priv)

    def test_run_probe_stage2_local_loopback_netns_and_teardown(self) -> None:
        seen_cmds: List[List[str]] = []
        expected_ns = wireguard.default_peer_netns_name()
        fake_diag = os.path.join(self.tmpdir, "diag")
        with open(fake_diag, "w", encoding="utf-8") as fh:
            fh.write("diag")

        def fake_which(name: str) -> Optional[str]:
            return f"/usr/bin/{name}" if name in ("ip", "tc", "wg", "bridge") else None

        def fake_run(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
            seen_cmds.append(list(cmd))
            if cmd[1:] == ["-V"]:
                return 0, "ip utility", ""
            if cmd[1:] == ["genkey"]:
                return 0, "cHJpdmF0ZWtleWJhc2U2NGZvcnRlc3Rpbmdvbmx5MTIz=\n", ""
            if cmd[1:4] == ["show", "wg-lab0", "dump"]:
                return (
                    0,
                    "priv\tlocalpub\t51820\toff\n"
                    "peerpub\t(none)\t127.0.0.1:51821\t10.99.77.2/32\t1734567890\t148\t220\toff\n",
                    "",
                )
            if cmd[1:4] == ["addr", "show", "dev"]:
                return 0, "inet 10.77.77.2/24 brd 10.77.77.255 scope global rndis0\n", ""
            if cmd[1:3] == ["link", "show"]:
                return 1, "", "does not exist"
            if cmd[1:3] == ["netns", "list"]:
                return 0, "", ""
            return 0, "", ""

        def fake_wg_runner(**kwargs: Any) -> Dict[str, Any]:
            return wireguard.run_wireguard_stage2(
                **kwargs,
                pubkey_runner=lambda _wg, _priv: (
                    0,
                    "cHVibGlja2V5YmFzZTY0Zm9ydGVzdGluZ29ubHkxMjM=\n",
                    "",
                ),
                udp_probe_fn=lambda _ip, _port, _payload: None,
            )

        env = {
            runtime.ENV_RUNTIME_ROOT: self.tmpdir,
            net_mesh_probe.ENV_OPT_IN: "1",
        }
        cfg = probe.ProbeConfig(
            stage2_active=True,
            duration_s=10,
            diag_path=fake_diag,
            install_signals=False,
            enable_watchdog=False,
        )
        report = probe.run_probe(
            cfg,
            env=env,
            which_fn=fake_which,
            run_cmd=fake_run,
            netlink_probe_fn=lambda: {
                "available": True,
                "status": "OK",
                "reason": "OK",
                "family_id": 29,
                "family_name": "wireguard",
                "detail": "ok",
            },
            deck_probe_fn=lambda **_kw: {"healthy": True, "http_status": 200},
            wg_runner=fake_wg_runner,
            htb_runner=lambda **_kw: {"status": "VERIFIED", "reason": "OK"},
        )
        self.assertEqual(report["status"], "VERIFIED")
        self.assertTrue(report["teardown"]["verification"]["clean"])
        self.assertIn(["/usr/bin/ip", "netns", "add", expected_ns], seen_cmds)
        self.assertIn(["/usr/bin/ip", "link", "set", "wg-lab1", "netns", expected_ns], seen_cmds)
        self.assertIn(["/usr/bin/ip", "netns", "del", expected_ns], seen_cmds)
        del_ns_idx = seen_cmds.index(["/usr/bin/ip", "netns", "del", expected_ns])
        del_wg0_idx = seen_cmds.index(["/usr/bin/ip", "link", "del", "dev", "wg-lab0"])
        self.assertLess(del_ns_idx, del_wg0_idx)

    def test_htb_interface_guardrails_and_command_generation(self) -> None:
        self.assertEqual(htb_qos.validate_htb_target_interface("wg-lab0")[0], True)
        self.assertEqual(htb_qos.validate_htb_target_interface("wlan0")[0], False)
        self.assertEqual(htb_qos.validate_htb_target_interface("rmnet_data0")[0], False)
        self.assertEqual(htb_qos.validate_htb_target_interface("rndis0", allow_rndis_qdisc=False)[0], False)
        self.assertEqual(htb_qos.validate_htb_target_interface("rndis0", allow_rndis_qdisc=True)[0], True)

        cmds = htb_qos.build_htb_setup_commands("wg-lab0", tc_path="/sbin/tc")
        self.assertGreaterEqual(len(cmds), 8)
        self.assertEqual(cmds[0][:6], ["/sbin/tc", "qdisc", "replace", "dev", "wg-lab0", "root"])
        flat = " ".join(" ".join(c) for c in cmds).lower()
        self.assertIn("htb", flat)
        self.assertIn("u32", flat)
        self.assertIn("8400", flat)
        self.assertIn("2222", flat)
        for forbidden in ("veth", "vxlan", "nft", "modprobe"):
            self.assertNotIn(forbidden, flat)

    def test_parse_tc_class_stats(self) -> None:
        sample = (
            "class htb 1:10 parent 1:1 dev wg-lab0 prio 1 rate 4Mbit ceil 10Mbit\n"
            " Sent 12800 bytes 64 pkt (dropped 0, overlimits 0 requeues 0)\n"
            "class htb 1:20 parent 1:1 dev wg-lab0 prio 3 rate 2Mbit ceil 6Mbit\n"
            " Sent 524288 bytes 400 pkt (dropped 3, overlimits 12 requeues 1)\n"
        )
        parsed = htb_qos.parse_tc_class_stats(sample)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["classid"], "1:10")
        self.assertEqual(parsed[0]["sent_bytes"], 12800)
        self.assertEqual(parsed[0]["dropped"], 0)
        self.assertEqual(parsed[1]["classid"], "1:20")
        self.assertEqual(parsed[1]["dropped"], 3)
        self.assertEqual(parsed[1]["overlimits"], 12)

    def test_htb_u32_dport_and_sport_filters_require_ip_tos(self) -> None:
        cmds = htb_qos.build_htb_setup_commands("wg-lab0", tc_path="/sbin/tc", control_port=8400)
        dport_filters = [c for c in cmds if "dport" in c and "8400" in c]
        sport_filters = [c for c in cmds if "sport" in c and "8400" in c]
        self.assertEqual(len(dport_filters), 1)
        self.assertEqual(len(sport_filters), 1)

        expected_tos_clause = ["match", "ip", "tos", hex(htb_qos.CONTROL_IP_TOS), "0xfc"]
        for label, filt in (("dport", dport_filters[0]), ("sport", sport_filters[0])):
            joined = " ".join(filt)
            self.assertIn(
                " ".join(expected_tos_clause),
                joined,
                f"Expected {label} 8400 filter to require match ip tos 0x10 0xfc: {filt}",
            )
            self.assertEqual(filt[-2:], ["flowid", "1:10"])

    def test_measure_single_http_get_sets_ip_tos_before_connect(self) -> None:
        srv = peer_server.create_peer_http_server("127.0.0.1", 0, bulk_bytes=16384)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()

        events: List[Tuple[str, Any]] = []
        real_socket_cls = socket.socket

        class _RecordingSocket(real_socket_cls):
            def setsockopt(self, level: int, optname: int, value: Any, *args: Any) -> None:
                if level == socket.IPPROTO_IP and optname == socket.IP_TOS:
                    events.append(("setsockopt_ip_tos", value))
                super().setsockopt(level, optname, value, *args)

            def connect(self, address: Any) -> None:
                events.append(("connect", address))
                super().connect(address)

        try:
            with mock.patch("deck.lab.net_mesh_probe.htb_qos.socket.socket", _RecordingSocket):
                rtt, status, nbytes, err = htb_qos._measure_single_http_get(
                    f"http://127.0.0.1:{port}/api/meta",
                    timeout=2.0,
                    ip_tos=htb_qos.CONTROL_IP_TOS,
                )
            self.assertIsNone(err)
            self.assertEqual(status, 200)
            self.assertIsNotNone(rtt)
            self.assertGreater(nbytes, 0)

            tos_indices = [
                i for i, (ev, val) in enumerate(events)
                if ev == "setsockopt_ip_tos" and val == htb_qos.CONTROL_IP_TOS
            ]
            connect_indices = [i for i, (ev, _val) in enumerate(events) if ev == "connect"]
            self.assertTrue(tos_indices, f"Expected setsockopt(IP_TOS, 0x10) call, got {events}")
            self.assertTrue(connect_indices, f"Expected connect() call, got {events}")
            self.assertLess(
                tos_indices[0],
                connect_indices[0],
                f"Expected IP_TOS to be set before connect(), got {events}",
            )
        finally:
            srv.shutdown()
            srv.server_close()

    def test_peer_http_server_per_route_tos_and_concurrent_benchmark(self) -> None:
        srv = peer_server.create_peer_http_server("127.0.0.1", 0, bulk_bytes=65536)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()

        try:
            phase = htb_qos.measure_control_and_bulk_phase(
                control_url=f"http://127.0.0.1:{port}/api/meta",
                bulk_url=f"http://127.0.0.1:{port}/ring/bench.bin",
                samples=6,
            )
            self.assertEqual(phase["status"], "OK")
            self.assertEqual(phase["samples_ok"], 6)
            self.assertIsNotNone(phase["rtt_ms"]["p95"])
            self.assertLess(phase["rtt_ms"]["p95"], 100.0)
            self.assertGreater(phase["bulk"]["bytes_transferred"], 0)
            self.assertIsNotNone(phase["bulk"]["throughput_bps"])
            self.assertEqual(srv.last_route_tos.get("/api/meta"), htb_qos.CONTROL_IP_TOS)
            self.assertEqual(srv.last_route_tos.get("/ring/bench.bin"), peer_server.BULK_IP_TOS)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_measure_single_http_get_handles_http_exceptions_and_invalid_urls(self) -> None:
        cases = [
            ("bad_status_line", b"NOT_HTTP_GARBAGE\r\n\r\n"),
            ("remote_disconnected_eof", b""),
            (
                "incomplete_read",
                b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n10\r\npartial",
            ),
            (
                "line_too_long",
                b"HTTP/1.1 200 OK\r\nX-Pad: " + (b"A" * 70000) + b"\r\n\r\n",
            ),
        ]
        for label, raw_payload in cases:
            with self.subTest(case=label):
                with _RawTcpServer(lambda _idx, data=raw_payload: data) as srv:
                    rtt, status, nbytes, err = htb_qos._measure_single_http_get(
                        f"http://127.0.0.1:{srv.port}/api/meta",
                        timeout=1.5,
                    )
                self.assertIsNone(rtt)
                self.assertIsNone(status)
                self.assertEqual(nbytes, 0)
                self.assertIsInstance(err, str)
                self.assertTrue(err, f"Expected non-empty error for {label}")

        # InvalidURL (control character / space in request target) and malformed port ValueError.
        with _RawTcpServer(lambda _idx: b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok") as srv:
            invalid_urls = [
                ("invalid_url_whitespace", f"http://127.0.0.1:{srv.port}/bad path"),
                ("invalid_port_nonnumeric", "http://127.0.0.1:notaport/api/meta"),
                ("invalid_port_out_of_range", "http://127.0.0.1:99999/api/meta"),
            ]
            for label, bad_url in invalid_urls:
                with self.subTest(case=label):
                    rtt, status, nbytes, err = htb_qos._measure_single_http_get(
                        bad_url,
                        timeout=1.5,
                    )
                    self.assertIsNone(rtt)
                    self.assertIsNone(status)
                    self.assertEqual(nbytes, 0)
                    self.assertIsInstance(err, str)
                    self.assertTrue(err, f"Expected non-empty error for {label}")

        # Empty str(exc) must fall back to exception class name.
        with mock.patch.object(
            htb_qos._TosHTTPConnection,
            "connect",
            side_effect=http.client.HTTPException(),
        ):
            rtt, status, nbytes, err = htb_qos._measure_single_http_get(
                "http://127.0.0.1:8400/api/meta",
                timeout=1.0,
            )
            self.assertIsNone(rtt)
            self.assertIsNone(status)
            self.assertEqual(nbytes, 0)
            self.assertEqual(err, "HTTPException")

    def test_measure_control_and_bulk_phase_returns_standby_on_protocol_errors(self) -> None:
        with (
            _RawTcpServer(lambda _idx: b"GARBAGE_STATUS\r\n\r\n") as ctrl_srv,
            _RawTcpServer(
                lambda _idx: b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n10\r\ntrunc"
            ) as bulk_srv,
        ):
            phase = htb_qos.measure_control_and_bulk_phase(
                control_url=f"http://127.0.0.1:{ctrl_srv.port}/api/meta",
                bulk_url=f"http://127.0.0.1:{bulk_srv.port}/ring/bench.bin",
                samples=6,
                timeout=1.5,
            )
        self.assertEqual(phase["status"], "STANDBY")
        self.assertEqual(phase["reason"], htb_qos.STANDBY_BENCHMARK_TARGET_UNREACHABLE)
        self.assertEqual(phase["samples_ok"], 0)
        self.assertEqual(len(phase["errors"]), 5)
        self.assertTrue(all(isinstance(e, str) and bool(e) for e in phase["errors"]))
        self.assertGreater(phase["bulk"]["errors"], 0)
        self.assertEqual(phase["bulk"]["bytes_transferred"], 0)

    def _start_throttled_bulk_server(
        self,
        *,
        bulk_total_bytes: int = 4 * 1024 * 1024,
        bulk_rate_bps: float = 6_000_000.0,
        control_delay_s: float = 0.03,
    ) -> Tuple[http.server.ThreadingHTTPServer, threading.Event, threading.Thread]:
        stop_streams = threading.Event()
        chunk_size = 16384
        chunk_payload = b"B" * chunk_size
        chunk_interval_s = (chunk_size * 8.0) / bulk_rate_bps

        class _ThrottledHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

            def do_GET(self) -> None:
                if self.path.startswith("/api/meta"):
                    if control_delay_s > 0:
                        stop_streams.wait(control_delay_s)
                    body = b'{"ok":true}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    try:
                        self.wfile.write(body)
                        self.wfile.flush()
                    except OSError:
                        pass
                    return

                if self.path.startswith("/ring/"):
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(bulk_total_bytes))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    sent = 0
                    while sent < bulk_total_bytes and not stop_streams.is_set():
                        to_send = min(chunk_size, bulk_total_bytes - sent)
                        try:
                            self.wfile.write(
                                chunk_payload if to_send == chunk_size else chunk_payload[:to_send]
                            )
                            self.wfile.flush()
                        except OSError:
                            break
                        sent += to_send
                        if sent < bulk_total_bytes:
                            stop_streams.wait(chunk_interval_s)
                    return

                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ThrottledHandler)
        srv.daemon_threads = True
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        return srv, stop_streams, thread

    def test_measure_control_and_bulk_phase_cancels_throttled_bulk_worker_and_snapshots_stats(
        self,
    ) -> None:
        bulk_total = 4 * 1024 * 1024
        srv, stop_streams, _thread = self._start_throttled_bulk_server(
            bulk_total_bytes=bulk_total,
            bulk_rate_bps=6_000_000.0,
            control_delay_s=0.03,
        )
        port = srv.server_address[1]
        try:
            t0 = time.monotonic()
            phase = htb_qos.measure_control_and_bulk_phase(
                control_url=f"http://127.0.0.1:{port}/api/meta",
                bulk_url=f"http://127.0.0.1:{port}/ring/bench.bin",
                samples=8,
                timeout=2.0,
            )
            elapsed = time.monotonic() - t0

            self.assertEqual(phase["status"], "OK")
            self.assertEqual(phase["samples_ok"], 8)
            # Full 4 MiB @ 6 Mbps would take >5.5s; cooperative cancel exits well before timeout+1s.
            self.assertLess(elapsed, 2.5)

            bulk = phase["bulk"]
            self.assertTrue(bulk["worker_stopped"])
            self.assertEqual(bulk["errors"], 0)
            self.assertGreater(bulk["bytes_transferred"], 0)
            self.assertLess(bulk["bytes_transferred"], bulk_total)
            self.assertIsNotNone(bulk["throughput_bps"])
            self.assertGreater(bulk["throughput_bps"], 0.0)

            # Returned bulk dict must be an immutable snapshot with no post-return mutation.
            snapshot = dict(bulk)
            time.sleep(0.15)
            self.assertEqual(phase["bulk"], snapshot)
        finally:
            stop_streams.set()
            srv.shutdown()
            srv.server_close()

    def test_measure_single_http_get_stop_event_pre_first_byte_and_stalled_server(self) -> None:
        # 1. stop_event already set before opening connection -> zero bytes, no error.
        already_stopped = threading.Event()
        already_stopped.set()
        rtt, status, nbytes, err = htb_qos._measure_single_http_get(
            "http://127.0.0.1:1/ring/bench.bin",
            timeout=1.0,
            stop_event=already_stopped,
        )
        self.assertIsNone(rtt)
        self.assertIsNone(status)
        self.assertEqual(nbytes, 0)
        self.assertIsNone(err)

        # 2. Stalled body read after headers: stop_event wakes read loop promptly.
        release_stalled = threading.Event()
        headers_sent = threading.Event()
        stalled_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        stalled_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        stalled_sock.bind(("127.0.0.1", 0))
        stalled_sock.listen(8)
        stalled_port = stalled_sock.getsockname()[1]

        def _serve_stalled(send_headers: bool) -> None:
            stalled_sock.settimeout(0.1)
            conns: List[socket.socket] = []
            try:
                while not release_stalled.is_set():
                    try:
                        c, _ = stalled_sock.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    conns.append(c)
                    try:
                        c.settimeout(0.2)
                        c.recv(4096)
                        if send_headers:
                            c.sendall(
                                b"HTTP/1.1 200 OK\r\nContent-Length: 4194304\r\nConnection: close\r\n\r\n"
                            )
                            headers_sent.set()
                    except OSError:
                        pass
            finally:
                for c in conns:
                    try:
                        c.close()
                    except OSError:
                        pass

        # 2a. Headers sent, body stalled -> stop_event returns 200 with 0 bytes and no error.
        t_body_stall = threading.Thread(target=_serve_stalled, args=(True,), daemon=True)
        t_body_stall.start()
        try:
            stop_ev = threading.Event()

            def _trigger_stop_after_headers() -> None:
                if headers_sent.wait(timeout=2.0):
                    release_stalled.wait(0.05)
                    stop_ev.set()

            stopper = threading.Thread(target=_trigger_stop_after_headers, daemon=True)
            stopper.start()
            t0 = time.monotonic()
            rtt, status, nbytes, err = htb_qos._measure_single_http_get(
                f"http://127.0.0.1:{stalled_port}/ring/bench.bin",
                timeout=2.0,
                max_read_bytes=4 * 1024 * 1024,
                stop_event=stop_ev,
            )
            elapsed = time.monotonic() - t0
            self.assertTrue(headers_sent.is_set())
            self.assertLess(elapsed, 1.5)
            self.assertIsNotNone(rtt)
            self.assertEqual(status, 200)
            self.assertEqual(nbytes, 0)
            self.assertIsNone(err)
        finally:
            release_stalled.set()
            stopper.join(timeout=1.0)
            t_body_stall.join(timeout=1.0)
            stalled_sock.close()

        # 2b. Stalled server before headers in measure_control_and_bulk_phase -> unblocks promptly.
        release_hdr_stall = threading.Event()
        hdr_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        hdr_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        hdr_sock.bind(("127.0.0.1", 0))
        hdr_sock.listen(8)
        hdr_port = hdr_sock.getsockname()[1]

        def _serve_no_headers() -> None:
            hdr_sock.settimeout(0.1)
            conns: List[socket.socket] = []
            try:
                while not release_hdr_stall.is_set():
                    try:
                        c, _ = hdr_sock.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    conns.append(c)
                    try:
                        c.settimeout(0.2)
                        c.recv(4096)
                    except OSError:
                        pass
            finally:
                for c in conns:
                    try:
                        c.close()
                    except OSError:
                        pass

        t_hdr_stall = threading.Thread(target=_serve_no_headers, daemon=True)
        t_hdr_stall.start()
        ctrl_srv = peer_server.create_peer_http_server("127.0.0.1", 0, bulk_bytes=16384)
        ctrl_port = ctrl_srv.server_address[1]
        ctrl_thread = threading.Thread(target=ctrl_srv.serve_forever, daemon=True)
        ctrl_thread.start()
        try:
            t0 = time.monotonic()
            phase = htb_qos.measure_control_and_bulk_phase(
                control_url=f"http://127.0.0.1:{ctrl_port}/api/meta",
                bulk_url=f"http://127.0.0.1:{hdr_port}/ring/bench.bin",
                samples=4,
                timeout=2.0,
            )
            elapsed = time.monotonic() - t0
            self.assertEqual(phase["status"], "OK")
            self.assertLess(elapsed, 1.5)
            self.assertTrue(phase["bulk"]["worker_stopped"])
            self.assertEqual(phase["bulk"]["bytes_transferred"], 0)
            self.assertEqual(phase["bulk"]["errors"], 0)
        finally:
            release_hdr_stall.set()
            t_hdr_stall.join(timeout=1.0)
            hdr_sock.close()
            ctrl_srv.shutdown()
            ctrl_srv.server_close()

    def test_htb_stage2_throttled_bulk_propagates_nonzero_min_bulk_bytes(self) -> None:
        srv, stop_streams, _thread = self._start_throttled_bulk_server(
            bulk_total_bytes=4 * 1024 * 1024,
            bulk_rate_bps=6_000_000.0,
            control_delay_s=0.03,
        )
        port = srv.server_address[1]
        wg0_stats = (
            "class htb 1:10 parent 1:1 dev wg-lab0 prio 1 rate 4Mbit ceil 10Mbit\n"
            " Sent 2048 bytes 15 pkt (dropped 0, overlimits 0 requeues 0)\n"
            "class htb 1:20 parent 1:1 dev wg-lab0 prio 3 rate 2Mbit ceil 6Mbit\n"
            " Sent 1024 bytes 10 pkt (dropped 0, overlimits 0 requeues 0)\n"
        )
        wg1_stats_high = (
            "class htb 1:10 parent 1:1 dev wg-lab1 prio 1 rate 4Mbit ceil 10Mbit\n"
            " Sent 4096 bytes 12 pkt (dropped 0, overlimits 0 requeues 0)\n"
            "class htb 1:20 parent 1:1 dev wg-lab1 prio 3 rate 2Mbit ceil 6Mbit\n"
            " Sent 4194304 bytes 2900 pkt (dropped 0, overlimits 20 requeues 0)\n"
        )
        wg1_stats_too_low = (
            "class htb 1:10 parent 1:1 dev wg-lab1 prio 1 rate 4Mbit ceil 10Mbit\n"
            " Sent 4096 bytes 12 pkt (dropped 0, overlimits 0 requeues 0)\n"
            "class htb 1:20 parent 1:1 dev wg-lab1 prio 3 rate 2Mbit ceil 6Mbit\n"
            " Sent 1 bytes 1 pkt (dropped 0, overlimits 0 requeues 0)\n"
        )

        def _make_cmd_runner(peer_stats: str):
            def _run(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
                if cmd[1:3] == ["route", "get"]:
                    return 0, "10.99.77.2 dev wg-lab0 src 10.99.77.1\n", ""
                if cmd[1:3] == ["qdisc", "show"]:
                    return 0, "qdisc noqueue 0: dev wg-lab0 root refcnt 2\n", ""
                if cmd == ["/sbin/tc", "-s", "class", "show", "dev", "wg-lab0"]:
                    return 0, wg0_stats, ""
                if cmd == [
                    "/sbin/ip",
                    "netns",
                    "exec",
                    "wg-lab-peer-77",
                    "/sbin/tc",
                    "-s",
                    "class",
                    "show",
                    "dev",
                    "wg-lab1",
                ]:
                    return 0, peer_stats, ""
                return 0, "", ""

            return _run

        try:
            # 1. Peer 1:20 counter covers transferred throttled bulk bytes -> VERIFIED with nonzero min_bulk_bytes.
            with mock.patch.object(
                htb_qos,
                "validate_benchmark_url_route",
                return_value=(True, "OK", {"interface": "wg-lab0"}),
            ):
                res_ok = htb_qos.run_htb_stage2(
                    target_iface="wg-lab0",
                    peer_iface="wg-lab1",
                    peer_netns="wg-lab-peer-77",
                    control_url=f"http://127.0.0.1:{port}/api/meta",
                    bulk_url=f"http://127.0.0.1:{port}/ring/bench.bin",
                    samples=6,
                    which_fn=lambda name: f"/sbin/{name}" if name in ("ip", "tc") else None,
                    run_cmd=_make_cmd_runner(wg1_stats_high),
                )
            self.assertEqual(res_ok["status"], "VERIFIED")
            shaped_bytes = res_ok["shaped"]["bulk"]["bytes_transferred"]
            self.assertGreater(shaped_bytes, 0)
            self.assertTrue(res_ok["shaped"]["bulk"]["worker_stopped"])
            self.assertEqual(
                res_ok["peer_class_counter_verification"]["min_bulk_bytes"],
                shaped_bytes,
            )
            self.assertTrue(res_ok["peer_class_counter_verification"]["bulk_bytes_ok"])

            # 2. Peer 1:20 counter below transferred bulk bytes -> STANDBY (proves nonzero threshold enforced).
            with mock.patch.object(
                htb_qos,
                "validate_benchmark_url_route",
                return_value=(True, "OK", {"interface": "wg-lab0"}),
            ):
                res_low = htb_qos.run_htb_stage2(
                    target_iface="wg-lab0",
                    peer_iface="wg-lab1",
                    peer_netns="wg-lab-peer-77",
                    control_url=f"http://127.0.0.1:{port}/api/meta",
                    bulk_url=f"http://127.0.0.1:{port}/ring/bench.bin",
                    samples=6,
                    which_fn=lambda name: f"/sbin/{name}" if name in ("ip", "tc") else None,
                    run_cmd=_make_cmd_runner(wg1_stats_too_low),
                )
            self.assertEqual(res_low["status"], "STANDBY")
            low_shaped_bytes = res_low["shaped"]["bulk"]["bytes_transferred"]
            self.assertGreater(low_shaped_bytes, 0)
            self.assertEqual(
                res_low["peer_class_counter_verification"]["min_bulk_bytes"],
                low_shaped_bytes,
            )
            self.assertFalse(res_low["peer_class_counter_verification"]["bulk_bytes_ok"])
        finally:
            stop_streams.set()
            srv.shutdown()
            srv.server_close()

    def test_resolve_bulk_url_defaults_in_loopback_mode(self) -> None:
        cfg_loopback = probe.ProbeConfig(stage2_active=True)
        self.assertEqual(
            probe.resolve_bulk_url(cfg_loopback),
            "http://10.99.77.2:8400/ring/bench.bin",
        )

        cfg_explicit = probe.ProbeConfig(
            stage2_active=True,
            bulk_url="http://10.99.77.2:8400/ring/custom.bin",
        )
        self.assertEqual(
            probe.resolve_bulk_url(cfg_explicit),
            "http://10.99.77.2:8400/ring/custom.bin",
        )

        cfg_disabled = probe.ProbeConfig(stage2_active=True, bulk_url="")
        self.assertIsNone(probe.resolve_bulk_url(cfg_disabled))

        cfg_remote = probe.ProbeConfig(
            stage2_active=True,
            peer_endpoint="192.168.1.50:51820",
            peer_public_key="cHVibGlja2V5=",
        )
        self.assertIsNone(probe.resolve_bulk_url(cfg_remote))

        cfg_rndis = probe.ProbeConfig(
            stage2_active=True,
            htb_iface="rndis0",
            allow_rndis_qdisc=True,
        )
        self.assertIsNone(probe.resolve_bulk_url(cfg_rndis))

    def test_run_probe_loopback_starts_peer_server_and_defaults_bulk_url(self) -> None:
        fake_diag = os.path.join(self.tmpdir, "diag")
        with open(fake_diag, "w", encoding="utf-8") as fh:
            fh.write("diag")
        seen_peer_server_args: Dict[str, Any] = {}
        seen_htb_args: Dict[str, Any] = {}

        def fake_which(name: str) -> Optional[str]:
            return f"/usr/bin/{name}" if name in ("ip", "tc", "wg", "bridge") else None

        def fake_run(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
            if cmd[1:] == ["-V"]:
                return 0, "ip utility", ""
            if cmd[1:4] == ["addr", "show", "dev"]:
                return 0, "inet 10.77.77.2/24 brd 10.77.77.255 scope global rndis0\n", ""
            if cmd[1:3] == ["link", "show"]:
                return 1, "", "does not exist"
            if cmd[1:3] == ["netns", "list"]:
                return 0, "", ""
            return 0, "", ""

        def fake_wg(**kwargs: Any) -> Dict[str, Any]:
            return {
                "status": "VERIFIED",
                "reason": "OK",
                "peer_netns": kwargs.get("peer_netns"),
            }

        def fake_peer_server(**kwargs: Any) -> Dict[str, Any]:
            seen_peer_server_args.update(kwargs)
            return {
                "ok": True,
                "pid": None,
                "bind_host": kwargs["bind_host"],
                "port": kwargs["port"],
                "peer_netns": kwargs["peer_netns"],
                "error": None,
            }

        def fake_htb(**kwargs: Any) -> Dict[str, Any]:
            seen_htb_args.update(kwargs)
            return {"status": "VERIFIED", "reason": "OK"}

        env = {
            runtime.ENV_RUNTIME_ROOT: self.tmpdir,
            net_mesh_probe.ENV_OPT_IN: "1",
        }
        cfg = probe.ProbeConfig(
            stage2_active=True,
            duration_s=10,
            diag_path=fake_diag,
            install_signals=False,
            enable_watchdog=False,
        )
        report = probe.run_probe(
            cfg,
            env=env,
            which_fn=fake_which,
            run_cmd=fake_run,
            netlink_probe_fn=lambda: {
                "available": True,
                "status": "OK",
                "reason": "OK",
                "family_id": 29,
                "family_name": "wireguard",
                "detail": "ok",
            },
            deck_probe_fn=lambda **_kw: {"healthy": True, "http_status": 200},
            wg_runner=fake_wg,
            htb_runner=fake_htb,
            peer_server_starter=fake_peer_server,
        )
        self.assertEqual(report["status"], "VERIFIED")
        self.assertEqual(seen_peer_server_args.get("bind_host"), "10.99.77.2")
        self.assertEqual(seen_peer_server_args.get("port"), 8400)
        self.assertEqual(
            seen_htb_args.get("control_url"),
            "http://10.99.77.2:8400/api/meta",
        )
        self.assertEqual(
            seen_htb_args.get("bulk_url"),
            "http://10.99.77.2:8400/ring/bench.bin",
        )
        self.assertTrue(report["stage2"]["peer_server"]["ok"])

    def test_benchmark_route_validation_and_default_tunnel_url(self) -> None:
        # Default control_url in loopback WireGuard mode targets peer tunnel IP (10.99.77.2).
        cfg_wg = probe.ProbeConfig(stage2_active=True)
        self.assertEqual(probe.resolve_control_url(cfg_wg), "http://10.99.77.2:8400/api/meta")

        # Loopback URLs are rejected whenever target_iface != "lo".
        for bad_url in (
            "http://127.0.0.1:8400/api/meta",
            "http://[::1]:8400/api/meta",
            "http://localhost:8400/api/meta",
        ):
            ok, reason, info = htb_qos.validate_benchmark_url_route(
                bad_url,
                "wg-lab0",
                ip_path="/sbin/ip",
                run_cmd=lambda _cmd, _t: (0, "10.99.77.2 dev wg-lab0 src 10.99.77.1\n", ""),
            )
            self.assertFalse(ok, f"Expected {bad_url} to be rejected on wg-lab0")
            self.assertTrue(reason.startswith(net_mesh_probe.STANDBY_BENCHMARK_ROUTE_MISMATCH))
            self.assertEqual(info["resolved_dev"], "lo")

        # Host whose `ip route get` resolves to lo or another iface is rejected.
        ok_wrong_dev, reason_wrong_dev, _ = htb_qos.validate_benchmark_url_route(
            "http://10.99.77.2:8400/api/meta",
            "wg-lab0",
            ip_path="/sbin/ip",
            run_cmd=lambda _cmd, _t: (0, "local 10.99.77.2 dev lo table local src 10.99.77.2\n", ""),
        )
        self.assertFalse(ok_wrong_dev)
        self.assertIn("resolved_lo_expected_wg-lab0", reason_wrong_dev)

        # Peer tunnel IP routing over wg-lab0 succeeds.
        ok_wg, reason_wg, info_wg = htb_qos.validate_benchmark_url_route(
            "http://10.99.77.2:8400/api/meta",
            "wg-lab0",
            ip_path="/sbin/ip",
            run_cmd=lambda _cmd, _t: (0, "10.99.77.2 dev wg-lab0 src 10.99.77.1 uid 0\n", ""),
        )
        self.assertTrue(ok_wg)
        self.assertEqual(reason_wg, "OK")
        self.assertEqual(info_wg["resolved_dev"], "wg-lab0")

        # Loopback URL is allowed only when target_iface == "lo".
        ok_lo, reason_lo, _ = htb_qos.validate_benchmark_url_route(
            "http://127.0.0.1:8400/api/meta",
            "lo",
            ip_path="/sbin/ip",
            run_cmd=lambda _cmd, _t: (0, "local 127.0.0.1 dev lo src 127.0.0.1\n", ""),
        )
        self.assertTrue(ok_lo)
        self.assertEqual(reason_lo, "OK")

        # run_htb_stage2 fails fast with STANDBY before touching tc when control_url bypasses target_iface.
        tc_called = False

        def fake_run(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
            nonlocal tc_called
            if cmd[0].endswith("tc"):
                tc_called = True
            return 0, "", ""

        res = htb_qos.run_htb_stage2(
            target_iface="wg-lab0",
            control_url="http://127.0.0.1:8400/api/meta",
            which_fn=lambda name: f"/sbin/{name}" if name in ("ip", "tc") else None,
            run_cmd=fake_run,
            phase_runner=lambda **_kw: {"status": "OK"},
        )
        self.assertFalse(tc_called)
        self.assertEqual(res["status"], "STANDBY")
        self.assertTrue(res["reason"].startswith(net_mesh_probe.STANDBY_BENCHMARK_ROUTE_MISMATCH))
        self.assertFalse(res["qdisc_attached"])

    def test_htb_stage2_requires_nonzero_1_10_and_1_20_packet_counters(self) -> None:
        both_nonzero = (
            "class htb 1:10 parent 1:1 dev wg-lab0 prio 1 rate 4Mbit ceil 10Mbit\n"
            " Sent 4096 bytes 12 pkt (dropped 0, overlimits 0 requeues 0)\n"
            "class htb 1:20 parent 1:1 dev wg-lab0 prio 3 rate 2Mbit ceil 6Mbit\n"
            " Sent 65536 bytes 50 pkt (dropped 0, overlimits 1 requeues 0)\n"
        )
        bulk_zero = (
            "class htb 1:10 parent 1:1 dev wg-lab0 prio 1 rate 4Mbit ceil 10Mbit\n"
            " Sent 4096 bytes 12 pkt (dropped 0, overlimits 0 requeues 0)\n"
            "class htb 1:20 parent 1:1 dev wg-lab0 prio 3 rate 2Mbit ceil 6Mbit\n"
            " Sent 0 bytes 0 pkt (dropped 0, overlimits 0 requeues 0)\n"
        )
        ctrl_zero = (
            "class htb 1:10 parent 1:1 dev wg-lab0 prio 1 rate 4Mbit ceil 10Mbit\n"
            " Sent 0 bytes 0 pkt (dropped 0, overlimits 0 requeues 0)\n"
            "class htb 1:20 parent 1:1 dev wg-lab0 prio 3 rate 2Mbit ceil 6Mbit\n"
            " Sent 65536 bytes 50 pkt (dropped 0, overlimits 1 requeues 0)\n"
        )

        def _make_runner(stats_stdout: str):
            def _run(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
                if cmd[1:3] == ["route", "get"]:
                    return 0, "10.99.77.2 dev wg-lab0 src 10.99.77.1\n", ""
                if cmd[1:3] == ["qdisc", "show"]:
                    return 0, "qdisc noqueue 0: dev wg-lab0 root refcnt 2\n", ""
                if cmd[1:4] == ["-s", "class", "show"]:
                    return 0, stats_stdout, ""
                return 0, "", ""
            return _run

        common_kwargs = {
            "target_iface": "wg-lab0",
            "control_url": "http://10.99.77.2:8400/api/meta",
            "bulk_url": "http://10.99.77.2:8401/bulk",
            "which_fn": lambda name: f"/sbin/{name}" if name in ("ip", "tc") else None,
            "phase_runner": lambda **_kw: {"status": "OK", "reason": "OK"},
        }

        res_ok = htb_qos.run_htb_stage2(run_cmd=_make_runner(both_nonzero), **common_kwargs)
        self.assertEqual(res_ok["status"], "VERIFIED")
        self.assertEqual(res_ok["reason"], "OK")
        self.assertEqual(res_ok["class_counter_verification"]["zero_classes"], [])

        res_bulk_zero = htb_qos.run_htb_stage2(run_cmd=_make_runner(bulk_zero), **common_kwargs)
        self.assertEqual(res_bulk_zero["status"], "STANDBY")
        self.assertEqual(res_bulk_zero["reason"], f"{net_mesh_probe.STANDBY_HTB_COUNTERS_ZERO}:1:20")

        res_ctrl_zero = htb_qos.run_htb_stage2(run_cmd=_make_runner(ctrl_zero), **common_kwargs)
        self.assertEqual(res_ctrl_zero["status"], "STANDBY")
        self.assertEqual(res_ctrl_zero["reason"], f"{net_mesh_probe.STANDBY_HTB_COUNTERS_ZERO}:1:10")

        # When bulk_url is None and control probes mark SYN packets before connect(),
        # zero packets leak into class 1:20 so counter verification fails with 1:20 zero.
        no_bulk_kwargs = dict(common_kwargs)
        no_bulk_kwargs["bulk_url"] = None
        res_no_bulk = htb_qos.run_htb_stage2(run_cmd=_make_runner(bulk_zero), **no_bulk_kwargs)
        self.assertEqual(res_no_bulk["status"], "STANDBY")
        self.assertEqual(res_no_bulk["reason"], f"{net_mesh_probe.STANDBY_HTB_COUNTERS_ZERO}:1:20")
        ok_cnt, cnt_reason, cnt_summary = htb_qos.verify_htb_class_counters(
            htb_qos.parse_tc_class_stats(bulk_zero)
        )
        self.assertFalse(ok_cnt)
        self.assertEqual(cnt_reason, f"{net_mesh_probe.STANDBY_HTB_COUNTERS_ZERO}:1:20")
        self.assertEqual(cnt_summary["zero_classes"], ["1:20"])

    def test_htb_netns_command_prefixing(self) -> None:
        root_cmds = htb_qos.build_htb_setup_commands("wg-lab1", tc_path="/sbin/tc")
        netns_cmds = htb_qos.build_htb_setup_commands(
            "wg-lab1",
            tc_path="/sbin/tc",
            netns="wg-lab-peer-42",
            ip_path="/sbin/ip",
        )
        self.assertEqual(len(netns_cmds), len(root_cmds))
        for raw, prefixed in zip(root_cmds, netns_cmds):
            self.assertEqual(raw[0], "/sbin/tc")
            self.assertEqual(
                prefixed,
                ["/sbin/ip", "netns", "exec", "wg-lab-peer-42", *raw],
            )

        seen_snap_cmds: List[List[str]] = []

        def fake_snap_run(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
            seen_snap_cmds.append(list(cmd))
            return 0, "qdisc noqueue 0: dev wg-lab1 root refcnt 2\n", ""

        snap = htb_qos.snapshot_interface_qdisc(
            "wg-lab1",
            tc_path="/sbin/tc",
            netns="wg-lab-peer-42",
            ip_path="/sbin/ip",
            run_cmd=fake_snap_run,
        )
        self.assertTrue(snap["ok"])
        self.assertEqual(snap["root_kind"], "noqueue")
        self.assertEqual(
            seen_snap_cmds,
            [
                [
                    "/sbin/ip",
                    "netns",
                    "exec",
                    "wg-lab-peer-42",
                    "/sbin/tc",
                    "qdisc",
                    "show",
                    "dev",
                    "wg-lab1",
                ]
            ],
        )

    def test_htb_stage2_shapes_and_verifies_peer_egress_and_min_bulk_bytes(self) -> None:
        wg0_stats = (
            "class htb 1:10 parent 1:1 dev wg-lab0 prio 1 rate 4Mbit ceil 10Mbit\n"
            " Sent 2048 bytes 15 pkt (dropped 0, overlimits 0 requeues 0)\n"
            "class htb 1:20 parent 1:1 dev wg-lab0 prio 3 rate 2Mbit ceil 6Mbit\n"
            " Sent 1024 bytes 10 pkt (dropped 0, overlimits 0 requeues 0)\n"
        )
        wg1_stats_full = (
            "class htb 1:10 parent 1:1 dev wg-lab1 prio 1 rate 4Mbit ceil 10Mbit\n"
            " Sent 4096 bytes 12 pkt (dropped 0, overlimits 0 requeues 0)\n"
            "class htb 1:20 parent 1:1 dev wg-lab1 prio 3 rate 2Mbit ceil 6Mbit\n"
            " Sent 1100000 bytes 800 pkt (dropped 0, overlimits 15 requeues 0)\n"
        )
        wg1_stats_small_bulk = (
            "class htb 1:10 parent 1:1 dev wg-lab1 prio 1 rate 4Mbit ceil 10Mbit\n"
            " Sent 4096 bytes 12 pkt (dropped 0, overlimits 0 requeues 0)\n"
            "class htb 1:20 parent 1:1 dev wg-lab1 prio 3 rate 2Mbit ceil 6Mbit\n"
            " Sent 65536 bytes 50 pkt (dropped 0, overlimits 0 requeues 0)\n"
        )
        wg1_stats_zero_ctrl = (
            "class htb 1:10 parent 1:1 dev wg-lab1 prio 1 rate 4Mbit ceil 10Mbit\n"
            " Sent 0 bytes 0 pkt (dropped 0, overlimits 0 requeues 0)\n"
            "class htb 1:20 parent 1:1 dev wg-lab1 prio 3 rate 2Mbit ceil 6Mbit\n"
            " Sent 1100000 bytes 800 pkt (dropped 0, overlimits 15 requeues 0)\n"
        )
        wg1_stats_zero_bulk = (
            "class htb 1:10 parent 1:1 dev wg-lab1 prio 1 rate 4Mbit ceil 10Mbit\n"
            " Sent 4096 bytes 12 pkt (dropped 0, overlimits 0 requeues 0)\n"
            "class htb 1:20 parent 1:1 dev wg-lab1 prio 3 rate 2Mbit ceil 6Mbit\n"
            " Sent 0 bytes 0 pkt (dropped 0, overlimits 0 requeues 0)\n"
        )

        def _make_runner(peer_stats_stdout: str, seen: List[List[str]]):
            def _run(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
                seen.append(list(cmd))
                if cmd[1:3] == ["route", "get"]:
                    return 0, "10.99.77.2 dev wg-lab0 src 10.99.77.1\n", ""
                if cmd[1:3] == ["qdisc", "show"]:
                    return 0, "qdisc noqueue 0: dev wg-lab0 root refcnt 2\n", ""
                if cmd == ["/sbin/tc", "-s", "class", "show", "dev", "wg-lab0"]:
                    return 0, wg0_stats, ""
                if cmd == [
                    "/sbin/ip",
                    "netns",
                    "exec",
                    "wg-lab-peer-99",
                    "/sbin/tc",
                    "-s",
                    "class",
                    "show",
                    "dev",
                    "wg-lab1",
                ]:
                    return 0, peer_stats_stdout, ""
                return 0, "", ""

            return _run

        bulk_phase = {
            "status": "OK",
            "reason": "OK",
            "bulk": {"bytes_transferred": 1048576},
        }
        common = {
            "target_iface": "wg-lab0",
            "peer_iface": "wg-lab1",
            "peer_netns": "wg-lab-peer-99",
            "control_url": "http://10.99.77.2:8400/api/meta",
            "bulk_url": "http://10.99.77.2:8400/ring/bench.bin",
            "which_fn": lambda name: f"/sbin/{name}" if name in ("ip", "tc") else None,
            "phase_runner": lambda **_kw: bulk_phase,
        }

        # 1. Passing case: wg-lab1 HTB commands executed in peer_netns and 1:20 bytes >= 1 MiB.
        seen_ok: List[List[str]] = []
        res_ok = htb_qos.run_htb_stage2(run_cmd=_make_runner(wg1_stats_full, seen_ok), **common)
        self.assertEqual(res_ok["status"], "VERIFIED")
        self.assertEqual(res_ok["reason"], "OK")
        peer_tc_setup_cmds = [
            c
            for c in seen_ok
            if c[:5] == ["/sbin/ip", "netns", "exec", "wg-lab-peer-99", "/sbin/tc"]
            and "replace" in c
            and "wg-lab1" in c
        ]
        self.assertEqual(len(peer_tc_setup_cmds), 8)
        self.assertEqual(len(res_ok["peer_tc_class_stats"]), 2)
        self.assertEqual(
            res_ok["peer_class_counter_verification"]["min_bulk_bytes"],
            1048576,
        )
        self.assertTrue(res_ok["peer_class_counter_verification"]["bulk_bytes_ok"])

        # 2. Failing case: wg-lab1 1:20 sent_bytes < transferred bulk payload -> STANDBY.
        seen_small: List[List[str]] = []
        res_small = htb_qos.run_htb_stage2(
            run_cmd=_make_runner(wg1_stats_small_bulk, seen_small),
            **common,
        )
        self.assertEqual(res_small["status"], "STANDBY")
        self.assertEqual(
            res_small["reason"],
            f"{net_mesh_probe.STANDBY_HTB_COUNTERS_ZERO}:1:20_bytes_65536_lt_1048576",
        )
        self.assertFalse(res_small["peer_class_counter_verification"]["bulk_bytes_ok"])

        # 3. Failing case: wg-lab1 1:10 packets == 0 -> STANDBY.
        seen_zctrl: List[List[str]] = []
        res_zctrl = htb_qos.run_htb_stage2(
            run_cmd=_make_runner(wg1_stats_zero_ctrl, seen_zctrl),
            **common,
        )
        self.assertEqual(res_zctrl["status"], "STANDBY")
        self.assertEqual(res_zctrl["reason"], f"{net_mesh_probe.STANDBY_HTB_COUNTERS_ZERO}:1:10")

        # 4. Bulk disabled (bulk_url=None): min_bulk_bytes stays 0, small non-zero packets pass,
        #    while zero 1:20 packets still fail with STANDBY.
        no_bulk_common = dict(common)
        no_bulk_common["bulk_url"] = None
        no_bulk_common["phase_runner"] = lambda **_kw: {
            "status": "OK",
            "reason": "OK",
            "bulk": {"bytes_transferred": 0},
        }
        seen_nobulk_ok: List[List[str]] = []
        res_nobulk_ok = htb_qos.run_htb_stage2(
            run_cmd=_make_runner(wg1_stats_small_bulk, seen_nobulk_ok),
            **no_bulk_common,
        )
        self.assertEqual(res_nobulk_ok["status"], "VERIFIED")
        self.assertEqual(res_nobulk_ok["peer_class_counter_verification"]["min_bulk_bytes"], 0)

        seen_nobulk_zero: List[List[str]] = []
        res_nobulk_zero = htb_qos.run_htb_stage2(
            run_cmd=_make_runner(wg1_stats_zero_bulk, seen_nobulk_zero),
            **no_bulk_common,
        )
        self.assertEqual(res_nobulk_zero["status"], "STANDBY")
        self.assertEqual(
            res_nobulk_zero["reason"],
            f"{net_mesh_probe.STANDBY_HTB_COUNTERS_ZERO}:1:20",
        )

        # 5. Protected peer_iface is rejected before running tc.
        protected_cmds: List[List[str]] = []
        res_prot = htb_qos.run_htb_stage2(
            target_iface="wg-lab0",
            peer_iface="wlan0",
            peer_netns="wg-lab-peer-99",
            which_fn=lambda name: f"/sbin/{name}" if name in ("ip", "tc") else None,
            run_cmd=lambda cmd, _t: (protected_cmds.append(list(cmd)) or 0, "", ""),
            phase_runner=lambda **_kw: bulk_phase,
        )
        self.assertEqual(res_prot["status"], "STANDBY")
        self.assertTrue(res_prot["reason"].startswith(net_mesh_probe.STANDBY_INTERFACE_PROTECTED))
        self.assertEqual(protected_cmds, [])

    def test_htb_stage2_peer_tc_setup_failure_returns_standby(self) -> None:
        for stderr_text, expected_reason in (
            ("RTNETLINK answers: Operation not permitted", net_mesh_probe.STANDBY_PERMISSION_DENIED),
            ("Cannot find device \"wg-lab1\"", net_mesh_probe.STANDBY_HTB_SETUP_FAILED),
        ):
            def _run(
                cmd: Sequence[str], _timeout: float, _err: str = stderr_text
            ) -> Tuple[int, str, str]:
                if cmd[1:3] == ["route", "get"]:
                    return 0, "10.99.77.2 dev wg-lab0 src 10.99.77.1\n", ""
                if cmd[1:3] == ["qdisc", "show"]:
                    return 0, "qdisc noqueue 0: dev wg-lab0 root refcnt 2\n", ""
                if (
                    cmd[:5] == ["/sbin/ip", "netns", "exec", "wg-lab-peer-99", "/sbin/tc"]
                    and "qdisc" in cmd
                    and "replace" in cmd
                ):
                    return 2, "", _err
                return 0, "", ""

            res = htb_qos.run_htb_stage2(
                target_iface="wg-lab0",
                peer_iface="wg-lab1",
                peer_netns="wg-lab-peer-99",
                control_url="http://10.99.77.2:8400/api/meta",
                bulk_url="http://10.99.77.2:8400/ring/bench.bin",
                which_fn=lambda name: f"/sbin/{name}" if name in ("ip", "tc") else None,
                run_cmd=_run,
                phase_runner=lambda **_kw: {"status": "OK", "reason": "OK"},
            )
            self.assertEqual(res["status"], "STANDBY")
            self.assertEqual(res["reason"], expected_reason)
            self.assertTrue(res["qdisc_attached"])
            self.assertIn("wg-lab1", res.get("detail", ""))

    def test_run_probe_propagates_peer_htb_only_in_loopback_wg_mode(self) -> None:
        fake_diag = os.path.join(self.tmpdir, "diag")
        with open(fake_diag, "w", encoding="utf-8") as fh:
            fh.write("diag")
        env = {
            runtime.ENV_RUNTIME_ROOT: self.tmpdir,
            net_mesh_probe.ENV_OPT_IN: "1",
        }
        expected_ns = wireguard.default_peer_netns_name()

        def fake_which(name: str) -> Optional[str]:
            return f"/usr/bin/{name}" if name in ("ip", "tc", "wg", "bridge") else None

        def fake_run(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
            if cmd[1:] == ["-V"]:
                return 0, "ip utility", ""
            if cmd[1:4] == ["addr", "show", "dev"]:
                return 0, "inet 10.77.77.2/24 brd 10.77.77.255 scope global rndis0\n", ""
            if cmd[1:3] == ["link", "show"]:
                return 1, "", "does not exist"
            if cmd[1:3] == ["netns", "list"]:
                return 0, "", ""
            return 0, "", ""

        def fake_wg(**kwargs: Any) -> Dict[str, Any]:
            return {
                "status": "VERIFIED",
                "reason": "OK",
                "peer_netns": kwargs.get("peer_netns"),
            }

        def fake_peer_server(**kwargs: Any) -> Dict[str, Any]:
            return {
                "ok": True,
                "pid": None,
                "bind_host": kwargs["bind_host"],
                "port": kwargs["port"],
                "peer_netns": kwargs["peer_netns"],
                "error": None,
            }

        netlink_ok = lambda: {
            "available": True,
            "status": "OK",
            "reason": "OK",
            "family_id": 29,
            "family_name": "wireguard",
            "detail": "ok",
        }

        # 1. Local loopback mode targeting wg-lab0 passes peer_iface and peer_netns.
        seen_loopback: Dict[str, Any] = {}
        report_lb = probe.run_probe(
            probe.ProbeConfig(
                stage2_active=True,
                duration_s=10,
                diag_path=fake_diag,
                install_signals=False,
                enable_watchdog=False,
            ),
            env=env,
            which_fn=fake_which,
            run_cmd=fake_run,
            netlink_probe_fn=netlink_ok,
            deck_probe_fn=lambda **_kw: {"healthy": True, "http_status": 200},
            wg_runner=fake_wg,
            htb_runner=lambda **kw: (seen_loopback.update(kw) or {"status": "VERIFIED", "reason": "OK"}),
            peer_server_starter=fake_peer_server,
        )
        self.assertEqual(report_lb["status"], "VERIFIED")
        self.assertEqual(seen_loopback.get("peer_iface"), "wg-lab1")
        self.assertEqual(seen_loopback.get("peer_netns"), expected_ns)

        # 2. Custom htb_runner stub without peer_iface/peer_netns remains compatible.
        def legacy_htb_runner(
            *,
            target_iface: str,
            allow_rndis_qdisc: bool,
            control_url: str,
            bulk_url: Optional[str],
            samples: int,
            which_fn: Any,
            run_cmd: Any,
            phase_runner: Any,
        ) -> Dict[str, Any]:
            return {"status": "VERIFIED", "reason": "OK", "interface": target_iface}

        report_legacy = probe.run_probe(
            probe.ProbeConfig(
                stage2_active=True,
                duration_s=10,
                diag_path=fake_diag,
                install_signals=False,
                enable_watchdog=False,
            ),
            env=env,
            which_fn=fake_which,
            run_cmd=fake_run,
            netlink_probe_fn=netlink_ok,
            deck_probe_fn=lambda **_kw: {"healthy": True, "http_status": 200},
            wg_runner=fake_wg,
            htb_runner=legacy_htb_runner,
            peer_server_starter=fake_peer_server,
        )
        self.assertEqual(report_legacy["status"], "VERIFIED")

        # 3. Remote-peer mode skips peer_iface and peer_netns.
        remote_key_path = os.path.join(self.tmpdir, "remote_wg_lab0.key")
        with open(remote_key_path, "w", encoding="utf-8") as fh:
            fh.write("cHJlcmVnaXN0ZXJlZHByaXZhdGVrZXlmb3J0ZXN0MTI=\n")
        os.chmod(remote_key_path, 0o600)
        seen_remote: Dict[str, Any] = {}
        report_remote = probe.run_probe(
            probe.ProbeConfig(
                stage2_active=True,
                duration_s=10,
                peer_endpoint="192.168.1.50:51820",
                peer_public_key="cHVibGlja2V5=",
                wg_private_key_file=remote_key_path,
                diag_path=fake_diag,
                install_signals=False,
                enable_watchdog=False,
            ),
            env=env,
            which_fn=fake_which,
            run_cmd=fake_run,
            netlink_probe_fn=netlink_ok,
            deck_probe_fn=lambda **_kw: {"healthy": True, "http_status": 200},
            wg_runner=fake_wg,
            htb_runner=lambda **kw: (seen_remote.update(kw) or {"status": "VERIFIED", "reason": "OK"}),
            peer_server_starter=fake_peer_server,
        )
        self.assertEqual(report_remote["status"], "VERIFIED")
        self.assertNotIn("peer_iface", seen_remote)
        self.assertNotIn("peer_netns", seen_remote)

        # 4. rndis0 mode (--allow-rndis-qdisc) skips peer_iface and peer_netns.
        seen_rndis: Dict[str, Any] = {}
        report_rndis = probe.run_probe(
            probe.ProbeConfig(
                stage2_active=True,
                duration_s=10,
                htb_iface="rndis0",
                allow_rndis_qdisc=True,
                diag_path=fake_diag,
                install_signals=False,
                enable_watchdog=False,
            ),
            env=env,
            which_fn=fake_which,
            run_cmd=fake_run,
            netlink_probe_fn=netlink_ok,
            deck_probe_fn=lambda **_kw: {"healthy": True, "http_status": 200},
            wg_runner=fake_wg,
            htb_runner=lambda **kw: (seen_rndis.update(kw) or {"status": "VERIFIED", "reason": "OK"}),
            peer_server_starter=fake_peer_server,
        )
        self.assertEqual(report_rndis["status"], "VERIFIED")
        self.assertNotIn("peer_iface", seen_rndis)
        self.assertNotIn("peer_netns", seen_rndis)

    def test_run_probe_skips_stage2b_htb_and_qdisc_teardown_when_stage2a_fails(self) -> None:
        fake_diag = os.path.join(self.tmpdir, "diag")
        with open(fake_diag, "w", encoding="utf-8") as fh:
            fh.write("diag")

        cases = [
            (net_mesh_probe.STANDBY_HANDSHAKE_TIMEOUT, None, False, "wg-lab0"),
            (net_mesh_probe.STANDBY_HANDSHAKE_TIMEOUT, "rndis0", True, "rndis0"),
            (net_mesh_probe.STANDBY_NETNS_UNAVAILABLE, None, False, "wg-lab0"),
            (net_mesh_probe.STANDBY_NETNS_UNAVAILABLE, "rndis0", True, "rndis0"),
        ]

        for idx, (wg_reason, htb_iface, allow_rndis_qdisc, expected_iface) in enumerate(cases):
            with self.subTest(wg_reason=wg_reason, htb_iface=expected_iface):
                case_root = os.path.join(self.tmpdir, f"case_{idx}")
                seen_cmds: List[List[str]] = []
                htb_calls: List[Dict[str, Any]] = []
                peer_server_calls: List[Dict[str, Any]] = []

                def fake_which(name: str) -> Optional[str]:
                    return f"/sbin/{name}" if name in ("ip", "tc", "wg", "bridge") else None

                def fake_run(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
                    seen_cmds.append(list(cmd))
                    if cmd[1:4] == ["addr", "show", "dev"]:
                        return 0, "inet 10.77.77.2/24 brd 10.77.77.255 scope global rndis0\n", ""
                    if cmd[1:3] == ["link", "show"]:
                        return 1, "", "does not exist"
                    if cmd[1:3] == ["netns", "list"]:
                        return 0, "", ""
                    return 0, "", ""

                def fake_wg_runner(**_kwargs: Any) -> Dict[str, Any]:
                    return {
                        "status": "STANDBY",
                        "reason": wg_reason,
                        "detail": f"simulated {wg_reason}",
                    }

                def fake_htb_runner(**kwargs: Any) -> Dict[str, Any]:
                    htb_calls.append(dict(kwargs))
                    return {"status": "VERIFIED", "reason": "OK"}

                def fake_peer_server(**kwargs: Any) -> Dict[str, Any]:
                    peer_server_calls.append(dict(kwargs))
                    return {"ok": True, "pid": 99999}

                cfg = probe.ProbeConfig(
                    stage2_active=True,
                    duration_s=10,
                    htb_iface=htb_iface,
                    allow_rndis_qdisc=allow_rndis_qdisc,
                    diag_path=fake_diag,
                    install_signals=False,
                    enable_watchdog=False,
                )
                report = probe.run_probe(
                    cfg,
                    env={
                        runtime.ENV_RUNTIME_ROOT: case_root,
                        net_mesh_probe.ENV_OPT_IN: "1",
                    },
                    which_fn=fake_which,
                    run_cmd=fake_run,
                    netlink_probe_fn=lambda: {
                        "available": True,
                        "status": "OK",
                        "reason": "OK",
                        "family_id": 29,
                        "family_name": "wireguard",
                        "detail": "ok",
                    },
                    deck_probe_fn=lambda **_kw: {"healthy": True, "http_status": 200},
                    wg_runner=fake_wg_runner,
                    htb_runner=fake_htb_runner,
                    peer_server_starter=fake_peer_server,
                )

                self.assertEqual(htb_calls, [])
                self.assertEqual(peer_server_calls, [])
                self.assertEqual(report["status"], "STANDBY")
                self.assertEqual(report["reason"], wg_reason)
                self.assertEqual(report["stage2"]["status"], "STANDBY")
                self.assertEqual(report["stage2"]["reason"], wg_reason)
                self.assertTrue(report["stage2"]["executed"])

                htb_res = report["stage2"]["htb_qos"]
                self.assertEqual(htb_res["status"], "STANDBY")
                self.assertEqual(htb_res["reason"], wg_reason)
                self.assertTrue(htb_res["skipped"])
                self.assertFalse(htb_res["qdisc_attached"])
                self.assertEqual(htb_res["interface"], expected_iface)

                self.assertTrue(report["teardown"]["verification"]["clean"])
                teardown_cmds = [
                    entry["cmd"] for entry in report["teardown"]["commands_executed"]
                ]
                self.assertFalse(
                    any(cmd[1:3] == ["qdisc", "del"] for cmd in teardown_cmds),
                    f"Unexpected tc qdisc del in teardown: {teardown_cmds}",
                )
                self.assertFalse(
                    any(cmd[1:3] == ["qdisc", "replace"] for cmd in seen_cmds),
                    f"Unexpected tc qdisc replace executed: {seen_cmds}",
                )
                self.assertIn(["/sbin/ip", "link", "del", "dev", "wg-lab0"], teardown_cmds)


class TestTeardownAndDeadmanWatchdog(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="net_mesh_td_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_teardown_command_sequencing_and_idempotency(self) -> None:
        key_file = os.path.join(self.tmpdir, "wg-lab0.key")
        with open(key_file, "w", encoding="utf-8") as fh:
            fh.write("secret\n")

        plan = teardown.TeardownPlan(
            wg_interfaces=["wg-lab0", "wg-lab1"],
            wg_netns=["wg-lab-peer-1234"],
            htb_interface="rndis0",
            htb_restore_kind="pfifo_fast",
            ephemeral_files=[key_file],
            ip_path="/sbin/ip",
            tc_path="/sbin/tc",
        )
        cmds = teardown.build_teardown_commands(plan)
        # HTB qdisc del -> restore pfifo_fast -> delete netns -> delete wg-lab0 -> delete wg-lab1
        self.assertEqual(
            cmds,
            [
                ["/sbin/tc", "qdisc", "del", "dev", "rndis0", "root"],
                ["/sbin/tc", "qdisc", "replace", "dev", "rndis0", "root", "pfifo_fast"],
                ["/sbin/ip", "netns", "del", "wg-lab-peer-1234"],
                ["/sbin/ip", "link", "del", "dev", "wg-lab0"],
                ["/sbin/ip", "link", "del", "dev", "wg-lab1"],
            ],
        )

        executed: List[List[str]] = []

        def fake_run(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
            executed.append(list(cmd))
            if cmd[1:3] == ["link", "show"]:
                return 1, "", "does not exist"
            if cmd[1:3] == ["netns", "list"]:
                return 0, "", ""
            if cmd[1:3] == ["qdisc", "show"]:
                return 0, "qdisc pfifo_fast 0: dev rndis0 root\n", ""
            return 0, "", ""

        mgr = teardown.TeardownManager(
            plan,
            duration_s=10,
            runtime_dir=self.tmpdir,
            run_cmd=fake_run,
            install_signals=False,
            enable_watchdog=False,
        )
        res1 = mgr.teardown()
        count_after_first = len(executed)
        res2 = mgr.teardown()  # idempotent second call
        self.assertEqual(len(executed), count_after_first)
        self.assertEqual(res1, res2)
        self.assertTrue(res1["verification"]["clean"])
        self.assertEqual(res1["verification"]["stale_netns"], [])
        self.assertFalse(os.path.exists(key_file))

        # Verify stale netns detection when ip netns list still contains the namespace.
        def fake_run_stale_ns(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
            if cmd[1:3] == ["link", "show"]:
                return 1, "", "does not exist"
            if cmd[1:3] == ["netns", "list"]:
                return 0, "wg-lab-peer-1234 (id: 0)\n", ""
            if cmd[1:3] == ["qdisc", "show"]:
                return 0, "qdisc pfifo_fast 0: dev rndis0 root\n", ""
            return 0, "", ""

        dirty = teardown.verify_clean_teardown(plan, run_cmd=fake_run_stale_ns)
        self.assertFalse(dirty["clean"])
        self.assertEqual(dirty["stale_netns"], ["wg-lab-peer-1234"])

    def test_deadman_watchdog_triggers_on_timeout_in_detached_subprocess(self) -> None:
        # Use harmless shims for ip and tc that log invocations to a file.
        shim_log = os.path.join(self.tmpdir, "shim_cmds.log")
        shim_bin = os.path.join(self.tmpdir, "fake_net_bin.sh")
        with open(shim_bin, "w", encoding="utf-8") as fh:
            fh.write(f"#!/bin/sh\necho \"$@\" >> {shim_log}\nexit 0\n")
        os.chmod(shim_bin, 0o755)

        key_file = os.path.join(self.tmpdir, "wg-lab0.key")
        with open(key_file, "w", encoding="utf-8") as fh:
            fh.write("ephemeral\n")

        trigger_log = os.path.join(self.tmpdir, "deadman_triggered.json")
        plan = teardown.TeardownPlan(
            wg_interfaces=["wg-lab0", "wg-lab1"],
            wg_netns=["wg-lab-peer-9999"],
            htb_interface="wg-lab0",
            ephemeral_files=[key_file],
            ip_path=shim_bin,
            tc_path=shim_bin,
            trigger_log_path=trigger_log,
        )
        wd = teardown.DeadmanWatchdog(
            plan,
            duration_s=0.3,
            runtime_dir=self.tmpdir,
            poll_interval_s=0.05,
        )
        pid = wd.arm()
        self.assertIsNotNone(pid)

        # Wait for the deadman timeout to fire without disarming.
        deadline = time.monotonic() + 5.0
        while not os.path.exists(trigger_log) and time.monotonic() < deadline:
            time.sleep(0.05)

        self.assertTrue(os.path.exists(trigger_log), "deadman watchdog did not fire on timeout")
        with open(trigger_log, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertTrue(payload["triggered"])
        self.assertEqual(payload["reason"], "deadman_timeout")
        self.assertFalse(os.path.exists(key_file))
        with open(shim_log, "r", encoding="utf-8") as fh:
            logged_lines = [ln.strip() for ln in fh.readlines()]
        self.assertEqual(
            logged_lines,
            [
                "qdisc del dev wg-lab0 root",
                "netns del wg-lab-peer-9999",
                "link del dev wg-lab0",
                "link del dev wg-lab1",
            ],
        )
        wd.disarm()

    def test_deadman_watchdog_sync_plan_atomically_updates_htb_restore_kind(self) -> None:
        shim_log = os.path.join(self.tmpdir, "shim_sync_cmds.log")
        shim_bin = os.path.join(self.tmpdir, "fake_sync_bin.sh")
        with open(shim_bin, "w", encoding="utf-8") as fh:
            fh.write(f"#!/bin/sh\necho \"$@\" >> {shim_log}\nexit 0\n")
        os.chmod(shim_bin, 0o755)

        trigger_log = os.path.join(self.tmpdir, "deadman_sync_triggered.json")
        plan = teardown.TeardownPlan(
            wg_interfaces=["wg-lab0"],
            htb_interface="rndis0",
            htb_restore_kind=None,
            ephemeral_files=[],
            ip_path=shim_bin,
            tc_path=shim_bin,
            trigger_log_path=trigger_log,
        )
        wd = teardown.DeadmanWatchdog(
            plan,
            duration_s=0.4,
            runtime_dir=self.tmpdir,
            poll_interval_s=0.05,
        )
        pid = wd.arm()
        self.assertIsNotNone(pid)
        plan_path = wd._plan_path
        self.assertIsNotNone(plan_path)
        assert plan_path is not None

        # Mutate in-memory plan after arm() and atomically sync to disk.
        plan.htb_restore_kind = "pfifo_fast"
        plan.wg_interfaces.append("wg-lab1")
        synced = wd.sync_plan()
        self.assertEqual(synced, plan_path)

        # Verify 0600 permissions, updated JSON contents, and no leftover temp files.
        mode = stat.S_IMODE(os.lstat(plan_path).st_mode)
        self.assertEqual(mode, 0o600)
        with open(plan_path, "r", encoding="utf-8") as fh:
            disk_plan = json.load(fh)
        self.assertEqual(disk_plan["htb_restore_kind"], "pfifo_fast")
        self.assertEqual(disk_plan["wg_interfaces"], ["wg-lab0", "wg-lab1"])
        leftover_tmps = [f for f in os.listdir(self.tmpdir) if ".tmp." in f]
        self.assertEqual(leftover_tmps, [])

        # Wait for deadman timeout and verify watchdog reloaded synced plan & restored pfifo_fast.
        deadline = time.monotonic() + 5.0
        while not os.path.exists(trigger_log) and time.monotonic() < deadline:
            time.sleep(0.05)

        self.assertTrue(os.path.exists(trigger_log), "deadman watchdog did not fire on timeout")
        with open(shim_log, "r", encoding="utf-8") as fh:
            logged_lines = [ln.strip() for ln in fh.readlines()]
        self.assertEqual(
            logged_lines,
            [
                "qdisc del dev rndis0 root",
                "qdisc replace dev rndis0 root pfifo_fast",
                "link del dev wg-lab0",
                "link del dev wg-lab1",
            ],
        )
        wd.disarm()

    def test_probe_syncs_watchdog_plan_after_stage2a_and_before_htb_qdisc_replace(self) -> None:
        env_with_opt = {
            runtime.ENV_RUNTIME_ROOT: self.tmpdir,
            net_mesh_probe.ENV_OPT_IN: "1",
        }
        runtime_dir = os.path.join(self.tmpdir, "net_mesh_probe")
        observed_plan_before_htb_replace: Dict[str, Any] = {}

        def _read_active_plan() -> Optional[Dict[str, Any]]:
            if not os.path.isdir(runtime_dir):
                return None
            for name in os.listdir(runtime_dir):
                if name.startswith(".teardown_plan_") and name.endswith(".json"):
                    with open(os.path.join(runtime_dir, name), "r", encoding="utf-8") as fh:
                        return json.load(fh)
            return None

        def fake_wg(**kwargs: Any) -> Dict[str, Any]:
            # Register an extra ephemeral key during Stage 2A.
            extra_key = os.path.join(self.tmpdir, "extra.key")
            with open(extra_key, "w", encoding="utf-8") as fh:
                fh.write("k\n")
            kwargs["registered_files"].append(extra_key)
            return {"status": "VERIFIED", "reason": "OK"}

        def fake_run(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
            if cmd[1:3] == ["addr", "show"]:
                return (
                    0,
                    "4: rndis0: <UP>\n    inet 10.77.77.2/24 brd 10.77.77.255 scope global rndis0\n",
                    "",
                )
            if cmd[1:3] == ["route", "get"]:
                return 0, "10.77.77.1 dev rndis0 src 10.77.77.2\n", ""
            if cmd[1:3] == ["qdisc", "show"]:
                return 0, "qdisc pfifo_fast 0: dev rndis0 root refcnt 2\n", ""
            if cmd[1:4] == ["qdisc", "replace", "dev"] and "htb" in cmd:
                # Snapshot the watchdog plan file RIGHT BEFORE HTB replaces the root qdisc!
                plan_on_disk = _read_active_plan()
                if plan_on_disk is not None:
                    observed_plan_before_htb_replace.update(plan_on_disk)
                return 0, "", ""
            if cmd[1:4] == ["-s", "class", "show"]:
                return (
                    0,
                    "class htb 1:10 parent 1:1 dev rndis0\n"
                    " Sent 1024 bytes 10 pkt (dropped 0, overlimits 0 requeues 0)\n"
                    "class htb 1:20 parent 1:1 dev rndis0\n"
                    " Sent 8192 bytes 20 pkt (dropped 0, overlimits 0 requeues 0)\n",
                    "",
                )
            if cmd[1:3] == ["link", "show"]:
                return 1, "", "does not exist"
            return 0, "", ""

        fake_diag = os.path.join(self.tmpdir, "diag")
        with open(fake_diag, "w", encoding="utf-8") as fh:
            fh.write("diag")

        cfg = probe.ProbeConfig(
            stage2_active=True,
            duration_s=15,
            htb_iface="rndis0",
            allow_rndis_qdisc=True,
            control_url="http://10.77.77.1:8400/api/meta",
            bulk_url="http://10.77.77.1:8401/bulk",
            diag_path=fake_diag,
            install_signals=False,
            enable_watchdog=True,
        )
        report = probe.run_probe(
            cfg,
            env=env_with_opt,
            which_fn=lambda name: f"/sbin/{name}" if name in ("ip", "tc", "wg", "bridge") else None,
            run_cmd=fake_run,
            netlink_probe_fn=lambda: {
                "available": True,
                "status": "OK",
                "reason": "OK",
                "family_id": 29,
                "family_name": "wireguard",
                "detail": "ok",
            },
            deck_probe_fn=lambda **_kw: {"healthy": True, "http_status": 200},
            htb_phase_runner=lambda **_kw: {"status": "OK", "reason": "OK"},
            wg_runner=fake_wg,
        )
        self.assertEqual(report["status"], "VERIFIED")
        self.assertEqual(observed_plan_before_htb_replace.get("htb_restore_kind"), "pfifo_fast")
        self.assertIn(
            os.path.join(self.tmpdir, "extra.key"),
            observed_plan_before_htb_replace.get("ephemeral_files", []),
        )

    def test_teardown_terminates_peer_server_before_netns_del_normal_and_watchdog(self) -> None:
        script_path = str(REPO_ROOT / "deck" / "lab" / "net_mesh_probe" / "peer_server.py")

        def _spawn_real_peer_server(tag: str) -> Tuple[subprocess.Popen[str], str, int]:
            ready_file = os.path.join(self.tmpdir, f"ready_{tag}.json")
            proc = subprocess.Popen(
                [
                    sys.executable,
                    script_path,
                    "--bind",
                    "127.0.0.1",
                    "--port",
                    "0",
                    "--bulk-bytes",
                    "8192",
                    "--ready-file",
                    ready_file,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                text=True,
                start_new_session=True,
            )
            deadline = time.monotonic() + 5.0
            while not os.path.exists(ready_file) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(os.path.exists(ready_file), f"peer_server ({tag}) failed to start")
            with open(ready_file, "r", encoding="utf-8") as fh:
                info = json.load(fh)
            return proc, ready_file, int(info["pid"])

        # 1. Normal TeardownManager.teardown() terminates peer server BEFORE ip netns del.
        proc1, ready1, pid1 = _spawn_real_peer_server("normal")
        pid1_alive_at_netns_del: List[bool] = []
        try:
            plan1 = teardown.TeardownPlan(
                wg_interfaces=["wg-lab0", "wg-lab1"],
                wg_netns=["wg-lab-peer-normal"],
                ephemeral_pids=[pid1],
                ephemeral_files=[ready1],
                ip_path="/sbin/ip",
                tc_path="/sbin/tc",
            )

            def fake_run(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
                if cmd[1:3] == ["netns", "del"]:
                    pid1_alive_at_netns_del.append(teardown._pid_alive(pid1))
                if cmd[1:3] == ["link", "show"]:
                    return 1, "", "does not exist"
                if cmd[1:3] == ["netns", "list"]:
                    return 0, "", ""
                return 0, "", ""

            mgr = teardown.TeardownManager(
                plan1,
                duration_s=10,
                runtime_dir=self.tmpdir,
                run_cmd=fake_run,
                install_signals=False,
                enable_watchdog=False,
            )
            res = mgr.teardown()
            self.assertEqual(pid1_alive_at_netns_del, [False])
            self.assertIn(pid1, res["terminated_pids"])
            self.assertTrue(res["verification"]["clean"])
            self.assertEqual(res["verification"]["stale_pids"], [])
            self.assertFalse(teardown._pid_alive(pid1))
            self.assertFalse(os.path.exists(ready1))
        finally:
            if proc1.poll() is None:
                proc1.kill()
                proc1.wait(timeout=2.0)

        # 2. Simulated DeadmanWatchdog timeout terminates peer server BEFORE ip netns del.
        proc2, ready2, pid2 = _spawn_real_peer_server("watchdog")
        try:
            shim_log = os.path.join(self.tmpdir, "wd_peer_shim.log")
            shim_bin = os.path.join(self.tmpdir, "wd_peer_shim.sh")
            with open(shim_bin, "w", encoding="utf-8") as fh:
                fh.write(
                    "#!/bin/sh\n"
                    f"if kill -0 {pid2} 2>/dev/null && ! grep -q '^State:.*Z' /proc/{pid2}/status 2>/dev/null; then alive=1; else alive=0; fi\n"
                    f"echo \"$alive:$*\" >> {shim_log}\n"
                    "exit 0\n"
                )
            os.chmod(shim_bin, 0o755)

            trigger_log = os.path.join(self.tmpdir, "wd_peer_triggered.json")
            plan2 = teardown.TeardownPlan(
                wg_interfaces=["wg-lab0", "wg-lab1"],
                wg_netns=["wg-lab-peer-wd"],
                ephemeral_pids=[],
                ephemeral_files=[ready2],
                ip_path=shim_bin,
                tc_path=shim_bin,
                trigger_log_path=trigger_log,
            )
            wd = teardown.DeadmanWatchdog(
                plan2,
                duration_s=0.35,
                runtime_dir=self.tmpdir,
                poll_interval_s=0.05,
            )
            wd.arm()
            plan2.ephemeral_pids.append(pid2)
            wd.sync_plan()

            deadline = time.monotonic() + 5.0
            while not os.path.exists(trigger_log) and time.monotonic() < deadline:
                time.sleep(0.05)

            self.assertTrue(os.path.exists(trigger_log), "deadman watchdog did not trigger")
            # Reap child in parent so kernel removes zombie entry.
            try:
                proc2.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
            self.assertFalse(teardown._pid_alive(pid2))
            self.assertFalse(os.path.exists(ready2))
            with open(trigger_log, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
            self.assertIn(pid2, payload["teardown"]["terminated_pids"])
            with open(shim_log, "r", encoding="utf-8") as fh:
                lines = [ln.strip() for ln in fh.readlines()]
            self.assertIn("0:netns del wg-lab-peer-wd", lines)
            wd.disarm()
        finally:
            if proc2.poll() is None:
                proc2.kill()
                proc2.wait(timeout=2.0)

    def test_signal_during_teardown_completes_cleanup_and_restores_handlers(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(sig=sig):
                orig_sigint = signal.getsignal(signal.SIGINT)
                orig_sigterm = signal.getsignal(signal.SIGTERM)
                key0 = os.path.join(self.tmpdir, f"wg-lab0-{int(sig)}.key")
                key1 = os.path.join(self.tmpdir, f"wg-lab1-{int(sig)}.key")
                for kf in (key0, key1):
                    with open(kf, "w", encoding="utf-8") as fh:
                        fh.write("secret\n")
                    os.chmod(kf, 0o600)

                plan = teardown.TeardownPlan(
                    wg_interfaces=["wg-lab0", "wg-lab1"],
                    wg_netns=[f"wg-lab-peer-mid-{int(sig)}"],
                    htb_interface="rndis0",
                    htb_restore_kind="pfifo_fast",
                    ephemeral_files=[key0, key1],
                    ip_path="/sbin/ip",
                    tc_path="/sbin/tc",
                )
                expected_cmds = teardown.build_teardown_commands(plan)
                executed: List[List[str]] = []
                signal_sent = False

                def fake_run(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
                    nonlocal signal_sent
                    executed.append(list(cmd))
                    if not signal_sent:
                        signal_sent = True
                        os.kill(os.getpid(), sig)
                    if cmd[1:3] == ["link", "show"]:
                        return 1, "", "does not exist"
                    if cmd[1:3] == ["netns", "list"]:
                        return 0, "", ""
                    if cmd[1:3] == ["qdisc", "show"]:
                        return 0, "qdisc pfifo_fast 0: dev rndis0 root\n", ""
                    return 0, "", ""

                mgr = teardown.TeardownManager(
                    plan,
                    duration_s=10,
                    runtime_dir=self.tmpdir,
                    run_cmd=fake_run,
                    install_signals=True,
                    enable_watchdog=True,
                )
                try:
                    wd_pid = mgr.arm()
                    self.assertIsNotNone(wd_pid)
                    assert wd_pid is not None
                    self.assertEqual(signal.getsignal(sig), mgr._handle_signal)

                    res = mgr.teardown()
                    self.assertEqual(executed[: len(expected_cmds)], expected_cmds)
                    self.assertFalse(os.path.exists(key0))
                    self.assertFalse(os.path.exists(key1))
                    self.assertTrue(res["verification"]["clean"])
                    self.assertEqual(mgr.signal_received, sig)
                    self.assertTrue(mgr._torn_down)
                    self.assertFalse(mgr._tearing_down)
                    self.assertIsNone(mgr._watchdog)
                    self.assertFalse(teardown._pid_alive(wd_pid))
                    self.assertEqual(signal.getsignal(signal.SIGINT), orig_sigint)
                    self.assertEqual(signal.getsignal(signal.SIGTERM), orig_sigterm)

                    count_after = len(executed)
                    self.assertEqual(mgr.teardown(), res)
                    self.assertEqual(len(executed), count_after)
                finally:
                    if mgr._watchdog is not None:
                        mgr._watchdog.disarm()
                        mgr._watchdog = None
                    signal.signal(signal.SIGINT, orig_sigint)
                    signal.signal(signal.SIGTERM, orig_sigterm)

    def test_second_signal_during_signal_triggered_teardown_completes_then_exits(self) -> None:
        orig_sigint = signal.getsignal(signal.SIGINT)
        orig_sigterm = signal.getsignal(signal.SIGTERM)
        key0 = os.path.join(self.tmpdir, "wg-lab0-nested.key")
        key1 = os.path.join(self.tmpdir, "wg-lab1-nested.key")
        for kf in (key0, key1):
            with open(kf, "w", encoding="utf-8") as fh:
                fh.write("secret\n")
            os.chmod(kf, 0o600)

        plan = teardown.TeardownPlan(
            wg_interfaces=["wg-lab0", "wg-lab1"],
            wg_netns=["wg-lab-peer-nested"],
            htb_interface="rndis0",
            htb_restore_kind="pfifo_fast",
            ephemeral_files=[key0, key1],
            ip_path="/sbin/ip",
            tc_path="/sbin/tc",
        )
        expected_cmds = teardown.build_teardown_commands(plan)
        executed: List[List[str]] = []
        nested_sent = False

        def fake_run(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
            nonlocal nested_sent
            executed.append(list(cmd))
            if not nested_sent:
                nested_sent = True
                os.kill(os.getpid(), signal.SIGINT)
            if cmd[1:3] == ["link", "show"]:
                return 1, "", "does not exist"
            if cmd[1:3] == ["netns", "list"]:
                return 0, "", ""
            if cmd[1:3] == ["qdisc", "show"]:
                return 0, "qdisc pfifo_fast 0: dev rndis0 root\n", ""
            return 0, "", ""

        mgr = teardown.TeardownManager(
            plan,
            duration_s=10,
            runtime_dir=self.tmpdir,
            run_cmd=fake_run,
            install_signals=True,
            enable_watchdog=True,
        )
        try:
            wd_pid = mgr.arm()
            self.assertIsNotNone(wd_pid)
            assert wd_pid is not None

            with self.assertRaises(SystemExit) as ctx:
                os.kill(os.getpid(), signal.SIGTERM)

            self.assertEqual(ctx.exception.code, 128 + int(signal.SIGTERM))
            self.assertEqual(executed[: len(expected_cmds)], expected_cmds)
            self.assertFalse(os.path.exists(key0))
            self.assertFalse(os.path.exists(key1))
            self.assertIsNotNone(mgr.last_teardown_result)
            assert mgr.last_teardown_result is not None
            self.assertTrue(mgr.last_teardown_result["verification"]["clean"])
            self.assertEqual(mgr.signal_received, signal.SIGINT)
            self.assertTrue(mgr._torn_down)
            self.assertFalse(mgr._tearing_down)
            self.assertIsNone(mgr._watchdog)
            self.assertFalse(teardown._pid_alive(wd_pid))
            self.assertEqual(signal.getsignal(signal.SIGINT), orig_sigint)
            self.assertEqual(signal.getsignal(signal.SIGTERM), orig_sigterm)
        finally:
            if mgr._watchdog is not None:
                mgr._watchdog.disarm()
                mgr._watchdog = None
            signal.signal(signal.SIGINT, orig_sigint)
            signal.signal(signal.SIGTERM, orig_sigterm)

    def test_pre_teardown_signal_runs_full_teardown_and_exits_with_128_plus_signum(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(sig=sig):
                orig_sigint = signal.getsignal(signal.SIGINT)
                orig_sigterm = signal.getsignal(signal.SIGTERM)
                key_file = os.path.join(self.tmpdir, f"wg-lab-pre-{int(sig)}.key")
                with open(key_file, "w", encoding="utf-8") as fh:
                    fh.write("secret\n")
                os.chmod(key_file, 0o600)

                plan = teardown.TeardownPlan(
                    wg_interfaces=["wg-lab0"],
                    wg_netns=[f"wg-lab-peer-pre-{int(sig)}"],
                    htb_interface="rndis0",
                    htb_restore_kind="pfifo_fast",
                    ephemeral_files=[key_file],
                    ip_path="/sbin/ip",
                    tc_path="/sbin/tc",
                )
                expected_cmds = teardown.build_teardown_commands(plan)
                executed: List[List[str]] = []

                def fake_run(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
                    executed.append(list(cmd))
                    if cmd[1:3] == ["link", "show"]:
                        return 1, "", "does not exist"
                    if cmd[1:3] == ["netns", "list"]:
                        return 0, "", ""
                    if cmd[1:3] == ["qdisc", "show"]:
                        return 0, "qdisc pfifo_fast 0: dev rndis0 root\n", ""
                    return 0, "", ""

                mgr = teardown.TeardownManager(
                    plan,
                    duration_s=10,
                    runtime_dir=self.tmpdir,
                    run_cmd=fake_run,
                    install_signals=True,
                    enable_watchdog=True,
                )
                try:
                    wd_pid = mgr.arm()
                    self.assertIsNotNone(wd_pid)
                    assert wd_pid is not None

                    with self.assertRaises(SystemExit) as ctx:
                        os.kill(os.getpid(), sig)

                    self.assertEqual(ctx.exception.code, 128 + int(sig))
                    self.assertEqual(executed[: len(expected_cmds)], expected_cmds)
                    self.assertFalse(os.path.exists(key_file))
                    self.assertIsNotNone(mgr.last_teardown_result)
                    assert mgr.last_teardown_result is not None
                    self.assertTrue(mgr.last_teardown_result["verification"]["clean"])
                    self.assertEqual(mgr.signal_received, sig)
                    self.assertTrue(mgr._torn_down)
                    self.assertFalse(mgr._tearing_down)
                    self.assertIsNone(mgr._watchdog)
                    self.assertFalse(teardown._pid_alive(wd_pid))
                    self.assertEqual(signal.getsignal(signal.SIGINT), orig_sigint)
                    self.assertEqual(signal.getsignal(signal.SIGTERM), orig_sigterm)

                    count_after = len(executed)
                    self.assertEqual(mgr.teardown(), mgr.last_teardown_result)
                    self.assertEqual(len(executed), count_after)
                finally:
                    if mgr._watchdog is not None:
                        mgr._watchdog.disarm()
                        mgr._watchdog = None
                    signal.signal(signal.SIGINT, orig_sigint)
                    signal.signal(signal.SIGTERM, orig_sigterm)

    def test_teardown_exception_resets_tearing_down_and_allows_retry(self) -> None:
        orig_sigint = signal.getsignal(signal.SIGINT)
        orig_sigterm = signal.getsignal(signal.SIGTERM)
        key_file = os.path.join(self.tmpdir, "wg-lab-exc.key")
        with open(key_file, "w", encoding="utf-8") as fh:
            fh.write("secret\n")

        plan = teardown.TeardownPlan(
            wg_interfaces=["wg-lab0"],
            ephemeral_files=[key_file],
            ip_path="/sbin/ip",
            tc_path="/sbin/tc",
        )
        should_fail = True

        def fake_run(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
            if should_fail:
                raise RuntimeError("injected teardown failure")
            if cmd[1:3] == ["link", "show"]:
                return 1, "", "does not exist"
            if cmd[1:3] == ["netns", "list"]:
                return 0, "", ""
            return 0, "", ""

        mgr = teardown.TeardownManager(
            plan,
            duration_s=10,
            runtime_dir=self.tmpdir,
            run_cmd=fake_run,
            install_signals=True,
            enable_watchdog=False,
        )
        try:
            mgr.arm()
            with self.assertRaises(RuntimeError):
                mgr.teardown()
            self.assertFalse(mgr._torn_down)
            self.assertFalse(mgr._tearing_down)
            self.assertTrue(os.path.exists(key_file))

            should_fail = False
            res = mgr.teardown()
            self.assertTrue(mgr._torn_down)
            self.assertFalse(mgr._tearing_down)
            self.assertTrue(res["verification"]["clean"])
            self.assertFalse(os.path.exists(key_file))
            self.assertEqual(signal.getsignal(signal.SIGINT), orig_sigint)
            self.assertEqual(signal.getsignal(signal.SIGTERM), orig_sigterm)
        finally:
            signal.signal(signal.SIGINT, orig_sigint)
            signal.signal(signal.SIGTERM, orig_sigterm)


class TestNonInterferenceAndLocalHttpBenchmark(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="net_mesh_ni_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_non_interference_healthy_and_regression_detection(self) -> None:
        fake_diag = os.path.join(self.tmpdir, "diag")
        with open(fake_diag, "w", encoding="utf-8") as fh:
            fh.write("diag")

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = b"x" * 8192 if self.path.startswith("/ring/") else b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()

        try:
            def run_ip_ok(_cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
                return (
                    0,
                    "4: rndis0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500\n"
                    "    inet 10.77.77.2/24 brd 10.77.77.255 scope global rndis0\n",
                    "",
                )

            def run_ip_lost(_cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
                return 0, "4: rndis0: <BROADCAST,MULTICAST,UP> mtu 1500\n", ""

            pre = non_interference.capture_non_interference_snapshot(
                deck_host="127.0.0.1",
                deck_port=port,
                diag_path=fake_diag,
                ip_path="/sbin/ip",
                run_cmd=run_ip_ok,
            )
            self.assertTrue(pre["rndis0"]["has_expected_addr"])
            self.assertTrue(pre["deck_server"]["healthy"])
            self.assertTrue(pre["dev_diag"]["untouched"])

            post_ok = non_interference.capture_non_interference_snapshot(
                deck_host="127.0.0.1",
                deck_port=port,
                diag_path=fake_diag,
                ip_path="/sbin/ip",
                run_cmd=run_ip_ok,
            )
            cmp_ok = non_interference.compare_non_interference(pre, post_ok)
            self.assertFalse(cmp_ok["interference_detected"])
            self.assertEqual(cmp_ok["regressions"], [])

            # Simulate rndis0 losing 10.77.77.2/24 -> interference detected
            post_bad = non_interference.capture_non_interference_snapshot(
                deck_host="127.0.0.1",
                deck_port=port,
                diag_path=fake_diag,
                ip_path="/sbin/ip",
                run_cmd=run_ip_lost,
            )
            cmp_bad = non_interference.compare_non_interference(pre, post_bad)
            self.assertTrue(cmp_bad["interference_detected"])
            self.assertIn("rndis0_lost_expected_addr", cmp_bad["regressions"])

            # Also verify real local HTTP benchmark phase against loopback server.
            phase = htb_qos.measure_control_and_bulk_phase(
                control_url=f"http://127.0.0.1:{port}/api/meta",
                bulk_url=f"http://127.0.0.1:{port}/ring/sample.pcap",
                samples=4,
            )
            self.assertEqual(phase["status"], "OK")
            self.assertEqual(phase["samples_ok"], 4)
            self.assertIsNotNone(phase["rtt_ms"]["p95"])
            self.assertGreater(phase["bulk"]["bytes_transferred"], 0)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_snapshot_deck_server_handles_http_exceptions_and_value_errors(self) -> None:
        cases = [
            ("bad_status_line", b"MALFORMED_LINE\r\n\r\n"),
            ("remote_disconnected_eof", b""),
            (
                "incomplete_read",
                b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n10\r\nshort",
            ),
            (
                "line_too_long",
                b"HTTP/1.1 200 OK\r\nX-Pad: " + (b"B" * 70000) + b"\r\n\r\n",
            ),
        ]
        for label, raw_payload in cases:
            with self.subTest(case=label):
                with _RawTcpServer(lambda _idx, data=raw_payload: data) as srv:
                    snap = non_interference.snapshot_deck_server(
                        host="127.0.0.1",
                        port=srv.port,
                        timeout=1.5,
                    )
                self.assertEqual(snap["status"], "UNREACHABLE")
                self.assertFalse(snap["reachable"])
                self.assertFalse(snap["healthy"])
                self.assertIsNone(snap["http_status"])
                self.assertIsNone(snap["latency_ms"])
                self.assertIsInstance(snap["error"], str)
                self.assertTrue(snap["error"], f"Expected non-empty error for {label}")

        # InvalidURL via whitespace in path and non-numeric port.
        with _RawTcpServer(lambda _idx: b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok") as srv:
            snap_bad_path = non_interference.snapshot_deck_server(
                host="127.0.0.1",
                port=srv.port,
                path="/bad path",
                timeout=1.5,
            )
            self.assertEqual(snap_bad_path["status"], "UNREACHABLE")
            self.assertFalse(snap_bad_path["reachable"])
            self.assertFalse(snap_bad_path["healthy"])
            self.assertTrue(snap_bad_path["error"])

        snap_bad_port = non_interference.snapshot_deck_server(
            host="127.0.0.1",
            port="notaport",  # type: ignore[arg-type]
            timeout=1.5,
        )
        self.assertEqual(snap_bad_port["status"], "UNREACHABLE")
        self.assertFalse(snap_bad_port["reachable"])
        self.assertFalse(snap_bad_port["healthy"])
        self.assertTrue(snap_bad_port["error"])

        # ValueError and empty str(exc) fallback.
        with mock.patch(
            "deck.lab.net_mesh_probe.non_interference.http.client.HTTPConnection",
            side_effect=ValueError("invalid port value"),
        ):
            snap_val = non_interference.snapshot_deck_server(host="127.0.0.1", port=8400)
            self.assertEqual(snap_val["status"], "UNREACHABLE")
            self.assertFalse(snap_val["healthy"])
            self.assertEqual(snap_val["error"], "invalid port value")

        with mock.patch(
            "deck.lab.net_mesh_probe.non_interference.http.client.HTTPConnection",
            side_effect=http.client.HTTPException(),
        ):
            snap_empty = non_interference.snapshot_deck_server(host="127.0.0.1", port=8400)
            self.assertEqual(snap_empty["status"], "UNREACHABLE")
            self.assertFalse(snap_empty["healthy"])
            self.assertEqual(snap_empty["error"], "HTTPException")

    def test_run_probe_persists_report_when_post_ni_gets_malformed_http_status(self) -> None:
        fake_diag = os.path.join(self.tmpdir, "diag")
        with open(fake_diag, "w", encoding="utf-8") as fh:
            fh.write("diag")

        def fake_which(name: str) -> Optional[str]:
            return f"/usr/bin/{name}" if name in ("ip", "tc", "wg", "bridge") else None

        def fake_run(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
            if cmd[1:] == ["-V"]:
                return 0, "ip utility", ""
            if cmd[1:4] == ["addr", "show", "dev"]:
                return 0, "inet 10.77.77.2/24 brd 10.77.77.255 scope global rndis0\n", ""
            if cmd[1:3] == ["link", "show"]:
                return 1, "", "does not exist"
            if cmd[1:3] == ["netns", "list"]:
                return 0, "", ""
            return 0, "", ""

        # First connection (pre_ni) returns HTTP 200; subsequent (post_ni) returns malformed status line.
        def deck_responder(conn_idx: int) -> bytes:
            if conn_idx == 0:
                return b'HTTP/1.1 200 OK\r\nContent-Length: 11\r\n\r\n{"ok":true}'
            return b"CORRUPTED_STATUS_LINE\r\n\r\n"

        env = {
            runtime.ENV_RUNTIME_ROOT: self.tmpdir,
            net_mesh_probe.ENV_OPT_IN: "1",
        }
        with _RawTcpServer(deck_responder) as deck_srv:
            cfg = probe.ProbeConfig(
                stage2_active=True,
                duration_s=10,
                deck_host="127.0.0.1",
                deck_port=deck_srv.port,
                diag_path=fake_diag,
                install_signals=False,
                enable_watchdog=False,
            )
            report = probe.run_probe(
                cfg,
                env=env,
                which_fn=fake_which,
                run_cmd=fake_run,
                netlink_probe_fn=lambda: {
                    "available": True,
                    "status": "OK",
                    "reason": "OK",
                    "family_id": 29,
                    "family_name": "wireguard",
                    "detail": "ok",
                },
                wg_runner=lambda **_kw: {"status": "VERIFIED", "reason": "OK"},
                htb_runner=lambda **_kw: {"status": "VERIFIED", "reason": "OK"},
            )

        self.assertEqual(report["status"], "STANDBY")
        self.assertEqual(report["reason"], "INTERFERENCE_DETECTED")
        ni = report["non_interference"]
        self.assertTrue(ni["interference_detected"])
        self.assertIn("deck_server_8400_regressed", ni["regressions"])
        self.assertTrue(ni["pre"]["deck_server"]["healthy"])
        self.assertEqual(ni["post"]["deck_server"]["status"], "UNREACHABLE")
        self.assertFalse(ni["post"]["deck_server"]["healthy"])
        self.assertTrue(ni["post"]["deck_server"]["error"])

        paths = report["runtime_paths"]
        self.assertTrue(os.path.isfile(paths["report_path"]))
        self.assertTrue(os.path.isfile(paths["jsonl_path"]))
        with open(paths["report_path"], "r", encoding="utf-8") as fh:
            persisted = json.load(fh)
        self.assertEqual(persisted["status"], "STANDBY")
        self.assertEqual(persisted["reason"], "INTERFERENCE_DETECTED")
        self.assertIn(
            "deck_server_8400_regressed",
            persisted["non_interference"]["regressions"],
        )

    def test_direct_chroot_style_cli_execution(self) -> None:
        script = REPO_ROOT / "deck" / "lab" / "net_mesh_probe" / "probe.py"
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        proc = subprocess.run(
            [sys.executable, str(script), "--help"],
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"Direct CLI --help failed: {proc.stderr}")
        self.assertIn("--stage2-active", proc.stdout)
        self.assertIn("--allow-rndis-qdisc", proc.stdout)
        self.assertIn("--wg-private-key-file", proc.stdout)


class TestEphemeralSubnetPolicyRuleAndTeardown(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="net_mesh_policy_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_policy_rule_installation_order_and_registration_before_setup(self) -> None:
        key_dir = os.path.join(self.tmpdir, "keys")
        events: List[str] = []
        seen_cmds: List[List[str]] = []
        registered_ifaces: List[str] = []
        registered_netns: List[str] = []
        registered_files: List[str] = []
        registered_rules: List[Dict[str, Any]] = []
        registered_tables: List[int] = []
        plan_snapshot_at_sync: Dict[str, Any] = {}

        def fake_which(name: str) -> Optional[str]:
            return f"/usr/bin/{name}" if name in ("ip", "wg") else None

        def fake_run(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
            cmd_list = list(cmd)
            seen_cmds.append(cmd_list)
            if cmd_list[1:3] in (["link", "add"], ["route", "replace"], ["rule", "add"]):
                events.append(" ".join(cmd_list[1:4]))
            if cmd_list[1:] == ["genkey"]:
                return 0, "cHJpdmF0ZWtleWJhc2U2NGZvcnRlc3Rpbmdvbmx5MTIz=\n", ""
            if cmd_list[1:4] == ["show", "wg-lab0", "dump"]:
                return (
                    0,
                    "priv\tlocalpub\t51820\toff\n"
                    "peerpub\t(none)\t127.0.0.1:51821\t10.99.77.2/32\t1734567890\t148\t220\toff\n",
                    "",
                )
            return 0, "", ""

        def fake_udp_probe(_ip: str, _port: int, _payload: bytes) -> None:
            events.append("udp_probe")

        def on_sync() -> None:
            events.append("plan_synced")
            plan_snapshot_at_sync["ip_rules"] = list(registered_rules)
            plan_snapshot_at_sync["route_tables"] = list(registered_tables)

        netd_rules = capabilities.parse_ip_rules(
            "0:\tfrom all lookup local\n"
            "10000:\tfrom all fwmark 0xc0000/0xd0000 lookup legacy_system\n"
            "15000:\tfrom all fwmark 0x0/0x10000 lookup wlan0\n"
        )

        res = wireguard.run_wireguard_stage2(
            key_dir=key_dir,
            handshake_timeout_s=1.0,
            which_fn=fake_which,
            run_cmd=fake_run,
            pubkey_runner=lambda _wg, _priv: (0, "cHVibGlja2V5YmFzZTY0Zm9ydGVzdGluZ29ubHkxMjM=\n", ""),
            udp_probe_fn=fake_udp_probe,
            existing_rules=netd_rules,
            registered_interfaces=registered_ifaces,
            registered_netns=registered_netns,
            registered_files=registered_files,
            registered_ip_rules=registered_rules,
            registered_route_tables=registered_tables,
            on_plan_updated=on_sync,
        )

        self.assertEqual(res["status"], "VERIFIED")
        self.assertEqual(
            res["policy_rule"],
            {"priority": 5000, "to": "10.99.77.0/30", "table": 51820},
        )
        self.assertEqual(res["route_table"], 51820)
        self.assertEqual(
            plan_snapshot_at_sync["ip_rules"],
            [{"priority": 5000, "to": "10.99.77.0/30", "table": 51820}],
        )
        self.assertEqual(plan_snapshot_at_sync["route_tables"], [51820])

        up_idx = seen_cmds.index(["/usr/bin/ip", "link", "set", "up", "dev", "wg-lab0"])
        route_idx = seen_cmds.index(
            ["/usr/bin/ip", "route", "replace", "10.99.77.0/30", "dev", "wg-lab0", "table", "51820"]
        )
        rule_idx = seen_cmds.index(
            ["/usr/bin/ip", "rule", "add", "pref", "5000", "to", "10.99.77.0/30", "lookup", "51820"]
        )
        self.assertLess(up_idx, route_idx)
        self.assertLess(route_idx, rule_idx)

        # Plan registration & sync occur before setup commands, and route/rule precede UDP probe.
        self.assertEqual(events[0], "plan_synced")
        self.assertLess(events.index("route replace 10.99.77.0/30"), events.index("udp_probe"))
        self.assertLess(events.index("rule add pref"), events.index("udp_probe"))

    def test_priority_selection_under_netd_and_low_priority_rules(self) -> None:
        std_netd = capabilities.parse_ip_rules(
            "0:\tfrom all lookup local\n"
            "10000:\tfrom all fwmark 0xc0000/0xd0000 lookup legacy_system\n"
            "15000:\tfrom all fwmark 0x0/0x10000 lookup wlan0\n"
        )
        self.assertEqual(wireguard.select_policy_rule_priority(std_netd), 5000)

        low_rules = capabilities.parse_ip_rules(
            "0:\tfrom all lookup local\n"
            "3000:\tfrom all lookup custom_vpn\n"
            "10000:\tfrom all fwmark 0xc0000/0xd0000 lookup legacy_system\n"
        )
        self.assertEqual(wireguard.select_policy_rule_priority(low_rules), 2999)

        exact_5000 = capabilities.parse_ip_rules(
            "0:\tfrom all lookup local\n"
            "5000:\tfrom all lookup existing_lab\n"
            "10000:\tfrom all lookup legacy_system\n"
        )
        self.assertEqual(wireguard.select_policy_rule_priority(exact_5000), 4999)

        exhausted = capabilities.parse_ip_rules(
            "0:\tfrom all lookup local\n"
            "1:\tfrom all lookup pinned\n"
        )
        self.assertIsNone(wireguard.select_policy_rule_priority(exhausted))

        # Verify run_wireguard_stage2 returns STANDBY_WG_SETUP_FAILED when no priority > 0 is free.
        seen_cmds: List[List[str]] = []
        res = wireguard.run_wireguard_stage2(
            key_dir=os.path.join(self.tmpdir, "keys_exhausted"),
            which_fn=lambda name: f"/usr/bin/{name}" if name in ("ip", "wg") else None,
            run_cmd=lambda cmd, _t: (
                seen_cmds.append(list(cmd))
                or ((0, "cHJpdmF0ZWtleQ==\n", "") if cmd[1:] == ["genkey"] else (0, "", ""))
            ),
            pubkey_runner=lambda _wg, _priv: (0, "cHVibGlja2V5=\n", ""),
            existing_rules=exhausted,
        )
        self.assertEqual(res["status"], "STANDBY")
        self.assertEqual(res["reason"], net_mesh_probe.STANDBY_WG_SETUP_FAILED)
        self.assertFalse(res["handshake_verified"])
        self.assertIsNone(res["rx_bytes"])
        self.assertIsNone(res["tx_bytes"])
        self.assertFalse(any(c[1:3] == ["link", "add"] for c in seen_cmds))

    def test_route_resolution_under_modeled_android_netd_priorities(self) -> None:
        """Model Android netd rules (10000/15000 -> wlan0) and verify ephemeral rule fixes ip route get."""
        import ipaddress as _ipaddress

        # Simulated kernel policy routing state (TB-X704V with active wlan0 + rndis0).
        policy_rules: List[Dict[str, Any]] = [
            {"priority": 0, "to": None, "table": "local"},
            {"priority": 10000, "to": None, "table": "legacy_system"},
            {"priority": 15000, "to": None, "table": "wlan0"},
            {"priority": 32766, "to": None, "table": "main"},
        ]
        route_tables: Dict[str, List[Tuple[str, str]]] = {
            "local": [],
            "legacy_system": [],
            "wlan0": [("0.0.0.0/0", "wlan0")],
            "main": [("10.77.77.0/24", "rndis0")],
        }

        def _format_rules() -> str:
            lines: List[str] = []
            for r in sorted(policy_rules, key=lambda item: item["priority"]):
                to_part = f" to {r['to']}" if r["to"] else ""
                lines.append(f"{r['priority']}:\tfrom all{to_part} lookup {r['table']}")
            return "\n".join(lines) + "\n"

        def _resolve_route(dest_ip: str) -> str:
            addr = _ipaddress.ip_address(dest_ip)
            for r in sorted(policy_rules, key=lambda item: item["priority"]):
                if r["to"] is not None:
                    if addr not in _ipaddress.ip_network(r["to"], strict=False):
                        continue
                for prefix, dev in route_tables.get(str(r["table"]), []):
                    if addr in _ipaddress.ip_network(prefix, strict=False):
                        return f"{dest_ip} dev {dev} table {r['table']}\n"
            return ""

        def fake_run(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
            if cmd[1:] == ["genkey"]:
                return 0, "cHJpdmF0ZWtleWJhc2U2NGZvcnRlc3Rpbmdvbmx5MTIz=\n", ""
            if cmd[1:3] == ["rule", "show"]:
                return 0, _format_rules(), ""
            if cmd[1:3] == ["addr", "add"] and "wg-lab0" in cmd:
                cidr = cmd[3]
                net = str(_ipaddress.ip_network(cidr, strict=False))
                route_tables["main"].append((net, "wg-lab0"))
                return 0, "", ""
            if cmd[1:3] == ["route", "replace"]:
                prefix = cmd[3]
                dev = cmd[cmd.index("dev") + 1]
                tbl = cmd[cmd.index("table") + 1]
                route_tables.setdefault(tbl, []).append((prefix, dev))
                return 0, "", ""
            if cmd[1:3] == ["rule", "add"]:
                prio = int(cmd[cmd.index("pref") + 1])
                to_cidr = cmd[cmd.index("to") + 1]
                tbl = cmd[cmd.index("lookup") + 1]
                policy_rules.append({"priority": prio, "to": to_cidr, "table": tbl})
                return 0, "", ""
            if cmd[1:3] == ["rule", "del"]:
                prio = int(cmd[cmd.index("pref") + 1])
                to_cidr = cmd[cmd.index("to") + 1]
                tbl = cmd[cmd.index("lookup") + 1]
                policy_rules[:] = [
                    r
                    for r in policy_rules
                    if not (r["priority"] == prio and r["to"] == to_cidr and str(r["table"]) == tbl)
                ]
                return 0, "", ""
            if cmd[1:4] == ["route", "flush", "table"]:
                tbl = cmd[4]
                route_tables.pop(tbl, None)
                return 0, "", ""
            if cmd[1:3] == ["route", "get"]:
                out = _resolve_route(cmd[3])
                return (0, out, "") if out else (2, "", "RTNETLINK answers: Network is unreachable")
            if cmd[1:4] == ["show", "wg-lab0", "dump"]:
                return (
                    0,
                    "priv\tlocalpub\t51820\toff\n"
                    "peerpub\t(none)\t127.0.0.1:51821\t10.99.77.2/32\t1734567890\t200\t300\toff\n",
                    "",
                )
            if cmd[1:3] == ["link", "show"]:
                return 1, "", "does not exist"
            if cmd[1:3] == ["netns", "list"]:
                return 0, "", ""
            return 0, "", ""

        # 1. Before Stage 2A installs the ephemeral rule, Android netd resolves 10.99.77.2 to wlan0.
        ok_before, reason_before, detail_before = htb_qos.validate_benchmark_url_route(
            "http://10.99.77.2:8400/api/meta",
            "wg-lab0",
            ip_path="/sbin/ip",
            run_cmd=fake_run,
        )
        self.assertFalse(ok_before)
        self.assertTrue(reason_before.startswith(net_mesh_probe.STANDBY_BENCHMARK_ROUTE_MISMATCH))
        self.assertEqual(detail_before["resolved_dev"], "wlan0")

        # 2. Run Stage 2A with tracked teardown plan; ephemeral rule steers 10.99.77.0/30 to wg-lab0.
        plan = teardown.TeardownPlan(ip_path="/sbin/ip", tc_path="/sbin/tc")
        wg_res = wireguard.run_wireguard_stage2(
            key_dir=os.path.join(self.tmpdir, "keys_netd"),
            handshake_timeout_s=1.0,
            which_fn=lambda name: f"/sbin/{name}" if name in ("ip", "wg") else None,
            run_cmd=fake_run,
            pubkey_runner=lambda _wg, _priv: (0, "cHVibGlja2V5YmFzZTY0Zm9ydGVzdGluZ29ubHkxMjM=\n", ""),
            udp_probe_fn=lambda _ip, _port, _payload: None,
            registered_interfaces=plan.wg_interfaces,
            registered_netns=plan.wg_netns,
            registered_files=plan.ephemeral_files,
            registered_ip_rules=plan.ip_rules,
            registered_route_tables=plan.route_tables,
        )
        self.assertEqual(wg_res["status"], "VERIFIED")

        # 3. Now validate_benchmark_url_route() resolves 10.99.77.2 to wg-lab0 with zero htb_qos changes.
        ok_after, reason_after, detail_after = htb_qos.validate_benchmark_url_route(
            "http://10.99.77.2:8400/api/meta",
            "wg-lab0",
            ip_path="/sbin/ip",
            run_cmd=fake_run,
        )
        self.assertTrue(ok_after)
        self.assertEqual(reason_after, "OK")
        self.assertEqual(detail_after["resolved_dev"], "wg-lab0")

        # 4. Production/LAN destinations remain untouched (scoped strictly to 10.99.77.0/30).
        rc_lan, out_lan, _ = fake_run(["/sbin/ip", "route", "get", "192.168.1.50"], 5.0)
        self.assertEqual(rc_lan, 0)
        self.assertIn("dev wlan0", out_lan)

        # 5. Teardown deletes the rule, flushes table 51820, and verifies clean state.
        teardown.execute_teardown(plan, run_cmd=fake_run)
        verify = teardown.verify_clean_teardown(plan, run_cmd=fake_run)
        self.assertTrue(verify["clean"])
        self.assertEqual(verify["stale_ip_rules"], [])
        self.assertNotIn("51820", route_tables)

    def test_policy_rule_failure_returns_standby_without_fabricated_counters(self) -> None:
        cases = [
            ("rule_perm", ["rule", "add"], "RTNETLINK answers: Operation not permitted", net_mesh_probe.STANDBY_PERMISSION_DENIED),
            ("rule_unsupported", ["rule", "add"], "RTNETLINK answers: Operation not supported", net_mesh_probe.STANDBY_WG_SETUP_FAILED),
            ("route_failed", ["route", "replace"], "RTNETLINK answers: Invalid argument", net_mesh_probe.STANDBY_WG_SETUP_FAILED),
        ]
        for label, fail_prefix, err_text, expected_reason in cases:
            with self.subTest(case=label):
                def fake_run(
                    cmd: Sequence[str],
                    _timeout: float,
                    _fail_prefix: List[str] = fail_prefix,
                    _err: str = err_text,
                ) -> Tuple[int, str, str]:
                    if cmd[1:] == ["genkey"]:
                        return 0, "cHJpdmF0ZWtleQ==\n", ""
                    if list(cmd[1:3]) == _fail_prefix:
                        return 2, "", _err
                    return 0, "", ""

                res = wireguard.run_wireguard_stage2(
                    key_dir=os.path.join(self.tmpdir, f"keys_{label}"),
                    which_fn=lambda name: f"/usr/bin/{name}" if name in ("ip", "wg") else None,
                    run_cmd=fake_run,
                    pubkey_runner=lambda _wg, _priv: (0, "cHVibGlja2V5=\n", ""),
                    existing_rules=[],
                )
                self.assertEqual(res["status"], "STANDBY")
                self.assertEqual(res["reason"], expected_reason)
                self.assertFalse(res["handshake_verified"])
                self.assertIsNone(res["latest_handshake_epoch"])
                self.assertIsNone(res["rx_bytes"])
                self.assertIsNone(res["tx_bytes"])

    def test_teardown_plan_serialization_command_order_and_stale_ip_rule_detection(self) -> None:
        plan = teardown.TeardownPlan(
            wg_interfaces=["wg-lab0", "wg-lab1"],
            wg_netns=["wg-lab-peer-42"],
            ip_rules=[{"priority": 5000, "to": "10.99.77.0/30", "table": 51820}],
            route_tables=[51820],
            htb_interface="wg-lab0",
            ip_path="/sbin/ip",
            tc_path="/sbin/tc",
        )
        serialized = plan.to_dict()
        restored = teardown.TeardownPlan.from_dict(serialized)
        self.assertEqual(restored.ip_rules, [{"priority": 5000, "to": "10.99.77.0/30", "table": 51820}])
        self.assertEqual(restored.route_tables, [51820])

        cmds = teardown.build_teardown_commands(restored)
        self.assertEqual(
            cmds,
            [
                ["/sbin/tc", "qdisc", "del", "dev", "wg-lab0", "root"],
                ["/sbin/ip", "rule", "del", "pref", "5000", "to", "10.99.77.0/30", "lookup", "51820"],
                ["/sbin/ip", "route", "flush", "table", "51820"],
                ["/sbin/ip", "netns", "del", "wg-lab-peer-42"],
                ["/sbin/ip", "link", "del", "dev", "wg-lab0"],
                ["/sbin/ip", "link", "del", "dev", "wg-lab1"],
            ],
        )

        # Stale lab rule present -> clean: False with stale_ip_rules populated.
        def fake_run_stale_rule(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
            if cmd[1:3] == ["link", "show"]:
                return 1, "", "does not exist"
            if cmd[1:3] == ["netns", "list"]:
                return 0, "", ""
            if cmd[1:3] == ["rule", "show"]:
                return (
                    0,
                    "0:\tfrom all lookup local\n"
                    "5000:\tfrom all to 10.99.77.0/30 lookup 51820\n"
                    "10000:\tfrom all fwmark 0xc0000/0xd0000 lookup legacy_system\n",
                    "",
                )
            return 0, "", ""

        dirty = teardown.verify_clean_teardown(restored, run_cmd=fake_run_stale_rule)
        self.assertFalse(dirty["clean"])
        self.assertEqual(len(dirty["stale_ip_rules"]), 1)
        self.assertEqual(dirty["stale_ip_rules"][0]["priority"], 5000)
        self.assertEqual(dirty["stale_ip_rules"][0]["to"], "10.99.77.0/30")
        self.assertEqual(dirty["stale_ip_rules"][0]["table"], "51820")

        # Only baseline Android netd rules remain -> clean: True, stale_ip_rules: [].
        def fake_run_clean_rules(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
            if cmd[1:3] == ["link", "show"]:
                return 1, "", "does not exist"
            if cmd[1:3] == ["netns", "list"]:
                return 0, "", ""
            if cmd[1:3] == ["rule", "show"]:
                return (
                    0,
                    "0:\tfrom all lookup local\n"
                    "10000:\tfrom all fwmark 0xc0000/0xd0000 lookup legacy_system\n"
                    "15000:\tfrom all fwmark 0x0/0x10000 lookup wlan0\n",
                    "",
                )
            return 0, "", ""

        clean = teardown.verify_clean_teardown(restored, run_cmd=fake_run_clean_rules)
        self.assertTrue(clean["clean"])
        self.assertEqual(clean["stale_ip_rules"], [])

    def test_run_probe_syncs_policy_rule_to_watchdog_before_setup_and_cleans_up(self) -> None:
        env_with_opt = {
            runtime.ENV_RUNTIME_ROOT: self.tmpdir,
            net_mesh_probe.ENV_OPT_IN: "1",
        }
        runtime_dir = os.path.join(self.tmpdir, "net_mesh_probe")
        observed_plan_at_rule_add: Dict[str, Any] = {}
        seen_cmds: List[List[str]] = []

        def _read_active_plan() -> Optional[Dict[str, Any]]:
            if not os.path.isdir(runtime_dir):
                return None
            for name in os.listdir(runtime_dir):
                if name.startswith(".teardown_plan_") and name.endswith(".json"):
                    with open(os.path.join(runtime_dir, name), "r", encoding="utf-8") as fh:
                        return json.load(fh)
            return None

        def fake_run(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
            cmd_list = list(cmd)
            seen_cmds.append(cmd_list)
            if cmd_list[1:] == ["-V"]:
                return 0, "ip utility", ""
            if cmd_list[1:] == ["genkey"]:
                return 0, "cHJpdmF0ZWtleWJhc2U2NGZvcnRlc3Rpbmdvbmx5MTIz=\n", ""
            if cmd_list[1:3] == ["rule", "show"]:
                return (
                    0,
                    "0:\tfrom all lookup local\n"
                    "4000:\tfrom all lookup early_netd\n"
                    "10000:\tfrom all fwmark 0xc0000/0xd0000 lookup legacy_system\n",
                    "",
                )
            if cmd_list[1:3] == ["rule", "add"]:
                plan_on_disk = _read_active_plan()
                if plan_on_disk is not None:
                    observed_plan_at_rule_add.update(plan_on_disk)
                return 0, "", ""
            if cmd_list[1:4] == ["show", "wg-lab0", "dump"]:
                return (
                    0,
                    "priv\tlocalpub\t51820\toff\n"
                    "peerpub\t(none)\t127.0.0.1:51821\t10.99.77.2/32\t1734567890\t148\t220\toff\n",
                    "",
                )
            if cmd_list[1:4] == ["addr", "show", "dev"]:
                return 0, "inet 10.77.77.2/24 brd 10.77.77.255 scope global rndis0\n", ""
            if cmd_list[1:3] == ["link", "show"]:
                return 1, "", "does not exist"
            if cmd_list[1:3] == ["netns", "list"]:
                return 0, "", ""
            return 0, "", ""

        fake_diag = os.path.join(self.tmpdir, "diag")
        with open(fake_diag, "w", encoding="utf-8") as fh:
            fh.write("diag")

        cfg = probe.ProbeConfig(
            stage2_active=True,
            duration_s=15,
            diag_path=fake_diag,
            install_signals=False,
            enable_watchdog=True,
        )
        report = probe.run_probe(
            cfg,
            env=env_with_opt,
            which_fn=lambda name: f"/sbin/{name}" if name in ("ip", "tc", "wg", "bridge") else None,
            run_cmd=fake_run,
            netlink_probe_fn=lambda: {
                "available": True,
                "status": "OK",
                "reason": "OK",
                "family_id": 29,
                "family_name": "wireguard",
                "detail": "ok",
            },
            deck_probe_fn=lambda **_kw: {"healthy": True, "http_status": 200},
            wg_runner=lambda **kw: wireguard.run_wireguard_stage2(
                **kw,
                pubkey_runner=lambda _wg, _priv: (0, "cHVibGlja2V5YmFzZTY0Zm9ydGVzdGluZ29ubHkxMjM=\n", ""),
                udp_probe_fn=lambda _ip, _port, _payload: None,
            ),
            htb_runner=lambda **_kw: {"status": "VERIFIED", "reason": "OK"},
            peer_server_starter=lambda **_kw: {"ok": True},
        )

        self.assertEqual(report["status"], "VERIFIED")
        self.assertTrue(report["teardown"]["verification"]["clean"])
        # Because Stage 1 observed a rule at priority 4000, priority 3999 was selected and synced BEFORE ip rule add.
        expected_rule = {"priority": 3999, "to": "10.99.77.0/30", "table": 51820}
        self.assertEqual(observed_plan_at_rule_add.get("ip_rules"), [expected_rule])
        self.assertEqual(observed_plan_at_rule_add.get("route_tables"), [51820])

        rule_del_idx = seen_cmds.index(
            ["/sbin/ip", "rule", "del", "pref", "3999", "to", "10.99.77.0/30", "lookup", "51820"]
        )
        route_flush_idx = seen_cmds.index(["/sbin/ip", "route", "flush", "table", "51820"])
        link_del_idx = seen_cmds.index(["/sbin/ip", "link", "del", "dev", "wg-lab0"])
        self.assertLess(rule_del_idx, link_del_idx)
        self.assertLess(route_flush_idx, link_del_idx)


if __name__ == "__main__":
    unittest.main()
