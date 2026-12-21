#!/usr/bin/env python3
"""Unit tests for shared deck/lab/soak.py, extended deck/lab/gates.py,
and soak + gate evaluators across gnss_probe, net_mesh_probe,
modem_ctrl_probe, and standalone_diag_probe.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

from deck.lab import gates as shared_gates
from deck.lab import soak as shared_soak
from deck.lab.gnss_probe import gates as gnss_gates
from deck.lab.gnss_probe import probe as gnss_probe
from deck.lab.gnss_probe import soak as gnss_soak
from deck.lab.modem_ctrl_probe import gates as modem_gates
from deck.lab.modem_ctrl_probe import probe as modem_probe
from deck.lab.net_mesh_probe import gates as net_mesh_gates
from deck.lab.net_mesh_probe import htb_qos as net_mesh_htb
from deck.lab.net_mesh_probe import probe as net_mesh_probe
from deck.lab import standalone_diag_probe as diag_probe


class _VirtualClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, float(seconds))


def _write_fake_proc_entry(
    proc_root: Path,
    pid: int,
    comm: str,
    cmdline: str,
    vmrss_kb: int = 10240,
    fds: Sequence[Tuple[str, str]] = (),
) -> None:
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "comm").write_text(comm + "\n", encoding="utf-8")
    (pdir / "cmdline").write_bytes(cmdline.encode("utf-8").replace(b" ", b"\x00") + b"\x00")
    (pdir / "status").write_text(f"Name:\t{comm}\nVmRSS:\t{vmrss_kb} kB\n", encoding="utf-8")
    fd_dir = pdir / "fd"
    fd_dir.mkdir(exist_ok=True)
    for fd_name, target in fds:
        link = fd_dir / fd_name
        if link.exists() or link.is_symlink():
            link.unlink()
        os.symlink(target, link)


class TestSharedSoakAndGates(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="lab_soak_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_run_soak_writes_valid_latest_soak_json_and_invokes_ticks(self) -> None:
        clock = _VirtualClock()
        ticks: List[int] = []

        def _sample() -> Dict[str, Any]:
            return {
                "ts": "2026-12-20T00:00:00Z",
                "production_rss_mb": 120.0,
                "lab_rss_mb": 25.0,
                "total_rss_mb": 145.0,
                "mem_available_mb": 900.0,
                "process_count": 5,
            }

        def _on_tick(idx: int, _elapsed: float) -> Dict[str, Any]:
            ticks.append(idx)
            return {"custom": idx}

        report = shared_soak.run_soak(
            out_dir=self.tmpdir,
            duration_sec=1200.0,
            interval_sec=60.0,
            min_duration_sec=1200.0,
            rss_budget_mb=350.0,
            sample_fn=_sample,
            oom_fn=lambda: {"accessible": True, "oom_events": []},
            on_tick=_on_tick,
            clock_fn=clock.monotonic,
            sleep_fn=clock.sleep,
        )
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["samples_count"], 21)
        self.assertEqual(len(ticks), 21)
        self.assertEqual(report["duration_nominal_sec"], 1200.0)
        self.assertEqual(report["elapsed_sec"], 1200.0)
        self.assertEqual(report["peak_total_rss_mb"], 145.0)
        latest = self.tmpdir / "latest_soak.json"
        self.assertTrue(latest.is_file())
        loaded = json.loads(latest.read_text(encoding="utf-8"))
        self.assertEqual(loaded["status"], "PASS")
        self.assertEqual(loaded["samples"][0]["module"]["custom"], 0)

    def test_run_soak_fails_on_rss_breach_short_duration_and_new_oom(self) -> None:
        clock = _VirtualClock()
        oom_calls = {"n": 0}

        def _oom() -> Dict[str, Any]:
            oom_calls["n"] += 1
            if oom_calls["n"] == 1:
                return {"accessible": True, "oom_events": []}
            return {"accessible": True, "oom_events": ["Out of memory: Killed process 42"]}

        report = shared_soak.run_soak(
            out_dir=self.tmpdir,
            duration_sec=120.0,
            interval_sec=60.0,
            min_duration_sec=1200.0,
            rss_budget_mb=350.0,
            sample_fn=lambda: {
                "ts": "2026-12-20T00:00:00Z",
                "production_rss_mb": 300.0,
                "lab_rss_mb": 80.0,
                "total_rss_mb": 380.0,
                "mem_available_mb": 100.0,
                "process_count": 6,
            },
            oom_fn=_oom,
            clock_fn=clock.monotonic,
            sleep_fn=clock.sleep,
        )
        self.assertEqual(report["status"], "FAIL")
        joined = " ".join(report["failure_reasons"])
        self.assertIn("380.0 MB >= 350.0 MB", joined)
        self.assertIn("OOM", joined)
        self.assertIn("120.0s < required 1200.0s", joined)

    def test_evaluate_soak_gate_dynamic_duration_label_and_counters(self) -> None:
        soak_payload = {
            "status": "PASS",
            "elapsed_sec": 600.0,
            "duration_nominal_sec": 600.0,
            "peak_total_rss_mb": 120.0,
            "new_oom_events": [],
            "netd_route_or_qdisc_resets": 2,
            "shaped_control_p95_ms": 115.0,
        }
        (self.tmpdir / "latest_soak.json").write_text(json.dumps(soak_payload), encoding="utf-8")

        res = shared_gates.evaluate_soak_gate(
            self.tmpdir,
            gate_number=2,
            gate_name="soak_30m",
            min_duration_sec=1800.0,
            rss_budget_mb=350.0,
            max_counters={"netd_route_or_qdisc_resets": 0},
            strict_max_metrics={"shaped_control_p95_ms": 100.0},
        )
        self.assertEqual(res["status"], "FAIL")
        self.assertIn("(30 min)", res["reason"])
        self.assertNotIn("(20 min)", res["reason"])
        self.assertIn("netd_route_or_qdisc_resets=2 > max 0", res["reason"])
        self.assertIn("shaped_control_p95_ms=115.0 >= limit 100.0", res["reason"])


class TestGnssSoakAndGates(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="gnss_soak_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_gnss_soak_transitions_gate2_pending_to_pass_and_fail(self) -> None:
        # Initially PENDING before any soak runs.
        g2_pending = gnss_gates.evaluate_gate_2(self.tmpdir)
        self.assertEqual(g2_pending["status"], "PENDING")

        # Run a compliant 1200s soak via gnss_probe/soak.py with mocked clock/RSS/OOM.
        clock = _VirtualClock()
        code, report = gnss_soak.run_gnss_soak(
            out_dir=self.tmpdir,
            duration_sec=1200.0,
            interval_sec=60.0,
            env={"DECK_LAB_GNSS_PROBE": "1"},
            dev_root=str(self.tmpdir / "empty_dev"),
            sample_fn=lambda: {
                "ts": "2026-12-20T00:00:00Z",
                "production_rss_mb": 100.0,
                "lab_rss_mb": 20.0,
                "total_rss_mb": 120.0,
                "mem_available_mb": 800.0,
                "process_count": 4,
            },
            oom_fn=lambda: {"accessible": True, "oom_events": []},
            clock_fn=clock.monotonic,
            sleep_fn=clock.sleep,
            install_signals=False,
        )
        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "PASS")
        self.assertTrue((self.tmpdir / "latest_soak.json").is_file())

        g2_pass = gnss_gates.evaluate_gate_2(self.tmpdir)
        self.assertEqual(g2_pass["status"], "PASS")

        # Now run a soak that breaches RSS >= 350 MB -> Gate 2 must FAIL.
        clock2 = _VirtualClock()
        code_fail, _ = gnss_probe.run_probe(
            out_dir=self.tmpdir,
            env={"DECK_LAB_GNSS_PROBE": "1"},
            dev_root=str(self.tmpdir / "empty_dev"),
            usb_bus_root=str(self.tmpdir / "empty_usb"),
            proc_root=str(self.tmpdir / "empty_proc"),
            sys_root=str(self.tmpdir / "empty_sys"),
            soak=True,
            soak_duration_s=1200.0,
            soak_interval_s=60.0,
            sample_fn=lambda: {
                "ts": "2026-12-20T00:00:00Z",
                "production_rss_mb": 310.0,
                "lab_rss_mb": 50.0,
                "total_rss_mb": 360.0,
                "mem_available_mb": 100.0,
                "process_count": 4,
            },
            oom_fn=lambda: {"accessible": True, "oom_events": []},
            clock_fn=clock2.monotonic,
            sleep_fn=clock2.sleep,
        )
        self.assertEqual(code_fail, 1)
        g2_fail = gnss_gates.evaluate_gate_2(self.tmpdir)
        self.assertEqual(g2_fail["status"], "FAIL")
        self.assertIn("360.0 MB >= 350.0 MB", g2_fail["reason"])


class TestNetMeshSoakHtbP95AndGates(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="net_mesh_soak_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_htb_qos_fails_when_shaped_p95_ge_100ms(self) -> None:
        both_nonzero = (
            "class htb 1:10 parent 1:1 dev wg-lab0 prio 1 rate 4Mbit ceil 10Mbit\n"
            " Sent 4096 bytes 12 pkt (dropped 0, overlimits 0 requeues 0)\n"
            "class htb 1:20 parent 1:1 dev wg-lab0 prio 3 rate 2Mbit ceil 6Mbit\n"
            " Sent 65536 bytes 50 pkt (dropped 0, overlimits 1 requeues 0)\n"
        )

        def _run_cmd(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
            if cmd[1:3] == ["route", "get"]:
                return 0, "10.99.77.2 dev wg-lab0 src 10.99.77.1\n", ""
            if cmd[1:3] == ["qdisc", "show"]:
                return 0, "qdisc noqueue 0: dev wg-lab0 root refcnt 2\n", ""
            if cmd[1:4] == ["-s", "class", "show"]:
                return 0, both_nonzero, ""
            return 0, "", ""

        res_high = net_mesh_htb.run_htb_stage2(
            target_iface="wg-lab0",
            control_url="http://10.99.77.2:8400/api/meta",
            bulk_url="http://10.99.77.2:8401/bulk",
            which_fn=lambda n: f"/sbin/{n}" if n in ("ip", "tc") else None,
            run_cmd=_run_cmd,
            phase_runner=lambda **_kw: {
                "status": "OK",
                "reason": "OK",
                "rtt_ms": {"min": 20.0, "p50": 50.0, "p95": 105.5, "max": 120.0},
            },
        )
        self.assertEqual(res_high["status"], "FAIL")
        self.assertIn("HTB_CONTROL_P95_EXCEEDED", res_high["reason"])

        res_ok = net_mesh_htb.run_htb_stage2(
            target_iface="wg-lab0",
            control_url="http://10.99.77.2:8400/api/meta",
            bulk_url="http://10.99.77.2:8401/bulk",
            which_fn=lambda n: f"/sbin/{n}" if n in ("ip", "tc") else None,
            run_cmd=_run_cmd,
            phase_runner=lambda **_kw: {
                "status": "OK",
                "reason": "OK",
                "rtt_ms": {"min": 5.0, "p50": 12.0, "p95": 24.5, "max": 30.0},
            },
        )
        self.assertEqual(res_ok["status"], "VERIFIED")

    def test_net_mesh_duration_ceilings_soak_netd_reset_and_gates(self) -> None:
        # Quick Stage 2 still enforces MAX_DURATION_S = 300.
        self.assertFalse(net_mesh_probe.validate_duration(301, soak_mode=False)[0])
        self.assertTrue(net_mesh_probe.validate_duration(1800, soak_mode=True)[0])
        self.assertFalse(net_mesh_probe.validate_duration(1801, soak_mode=True)[0])

        # Run a compliant 1800s soak with 0 netd resets and p95 < 100 ms.
        clock = _VirtualClock()
        report_path = str(self.tmpdir / "net_mesh_probe_report.json")
        cfg = net_mesh_probe.ProbeConfig(
            stage2_active=True,
            soak_mode=True,
            duration_s=1800,
            soak_interval_s=300.0,
            lockfile=str(self.tmpdir / "net.lock"),
            report_path=report_path,
            jsonl_path=str(self.tmpdir / "net.jsonl"),
            key_dir=str(self.tmpdir / "keys"),
            install_signals=False,
            enable_watchdog=False,
        )

        def _make_cmd_runner(drop_qdisc_on_tick: int = -1):
            qdisc_calls = {"n": 0}

            def _run_cmd(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
                if cmd[1:3] == ["route", "show"]:
                    return 0, "10.99.77.0/30 dev wg-lab0 proto kernel scope link\n", ""
                if cmd[1:3] == ["qdisc", "show"]:
                    qdisc_calls["n"] += 1
                    if drop_qdisc_on_tick > 0 and qdisc_calls["n"] == drop_qdisc_on_tick:
                        return 0, "qdisc pfifo_fast 0: dev wg-lab0 root\n", ""
                    return 0, "qdisc htb 1: dev wg-lab0 root r2q 10 default 0x20\n", ""
                if cmd[1:3] == ["link", "show"]:
                    return 1, "", "Device does not exist"
                if cmd[1:3] == ["addr", "show"]:
                    return 0, "inet 10.77.77.2/24\n", ""
                return 0, "", ""

            return _run_cmd

        ok_htb = {
            "status": "VERIFIED",
            "reason": "OK",
            "shaped": {"status": "OK", "rtt_ms": {"p95": 35.0}},
        }
        report = net_mesh_probe.run_probe(
            cfg,
            env={"DECK_LAB_NET_MESH_PROBE": "1"},
            which_fn=lambda n: f"/sbin/{n}",
            run_cmd=_make_cmd_runner(),
            netlink_probe_fn=lambda: {"available": True, "status": "OK", "reason": "OK"},
            deck_probe_fn=lambda **_kw: {"reachable": True, "http_status": 200},
            wg_runner=lambda **_kw: {"status": "VERIFIED", "reason": "OK"},
            htb_runner=lambda **_kw: ok_htb,
            soak_sample_fn=lambda: {
                "ts": "2026-12-20T00:00:00Z",
                "production_rss_mb": 110.0,
                "lab_rss_mb": 15.0,
                "total_rss_mb": 125.0,
                "mem_available_mb": 850.0,
                "process_count": 5,
            },
            soak_oom_fn=lambda: {"accessible": True, "oom_events": []},
            clock_fn=clock.monotonic,
            sleep_fn=clock.sleep,
        )
        self.assertEqual(report["status"], "VERIFIED")
        self.assertEqual(report["stage2"]["soak"]["status"], "PASS")
        self.assertEqual(report["stage2"]["soak"]["netd_route_or_qdisc_resets"], 0)
        self.assertTrue((self.tmpdir / "latest_soak.json").is_file())

        # Gate evaluation: without cold reboot -> Gate 3 PENDING, graduation_ready False.
        gates_no_reboot = net_mesh_gates.evaluate_all_gates(self.tmpdir)
        self.assertFalse(gates_no_reboot["graduation_ready"])
        self.assertEqual(gates_no_reboot["gates"][0]["status"], "PASS")
        self.assertEqual(gates_no_reboot["gates"][1]["status"], "PASS")
        self.assertEqual(gates_no_reboot["gates"][2]["status"], "PENDING")

        # With cold reboot attested -> graduation_ready True.
        gates_ready = net_mesh_gates.evaluate_all_gates(self.tmpdir, cold_reboot_verified=True)
        self.assertTrue(gates_ready["graduation_ready"])

        # Simulate a netd qdisc reset on tick 2 -> soak & Gate 2 must FAIL.
        clock2 = _VirtualClock()
        report_reset = net_mesh_probe.run_probe(
            cfg,
            env={"DECK_LAB_NET_MESH_PROBE": "1"},
            which_fn=lambda n: f"/sbin/{n}",
            run_cmd=_make_cmd_runner(drop_qdisc_on_tick=2),
            netlink_probe_fn=lambda: {"available": True, "status": "OK", "reason": "OK"},
            deck_probe_fn=lambda **_kw: {"reachable": True, "http_status": 200},
            wg_runner=lambda **_kw: {"status": "VERIFIED", "reason": "OK"},
            htb_runner=lambda **_kw: ok_htb,
            soak_sample_fn=lambda: {
                "ts": "2026-12-20T00:00:00Z",
                "production_rss_mb": 110.0,
                "lab_rss_mb": 15.0,
                "total_rss_mb": 125.0,
                "mem_available_mb": 850.0,
                "process_count": 5,
            },
            soak_oom_fn=lambda: {"accessible": True, "oom_events": []},
            clock_fn=clock2.monotonic,
            sleep_fn=clock2.sleep,
        )
        self.assertEqual(report_reset["stage2"]["soak"]["status"], "FAIL")
        self.assertGreater(report_reset["stage2"]["soak"]["netd_qdisc_resets"], 0)
        g2_reset = net_mesh_gates.evaluate_gate_2(self.tmpdir)
        self.assertEqual(g2_reset["status"], "FAIL")
        self.assertIn("netd_route_or_qdisc_resets", g2_reset["reason"])


class TestModemCtrlSoakAndGates(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="modem_soak_test_"))
        self.proc_root = self.tmpdir / "proc"
        self.proc_root.mkdir()
        self.diag_file = self.tmpdir / "diag"
        self.diag_file.write_text("", encoding="utf-8")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_periodic_polling_detects_daemon_restart_and_diag_contention(self) -> None:
        _write_fake_proc_entry(self.proc_root, 1001, "rild", "/vendor/bin/rild")
        _write_fake_proc_entry(self.proc_root, 1002, "qmuxd", "/vendor/bin/qmuxd")
        _write_fake_proc_entry(
            self.proc_root,
            2001,
            "python3",
            "python3 /root/deck/lte/lte_watch.py",
            fds=[("3", str(self.diag_file))],
        )

        clock = _VirtualClock()
        sleep_calls = {"n": 0}

        def _sleep_and_mutate(sec: float) -> None:
            clock.sleep(sec)
            sleep_calls["n"] += 1
            if sleep_calls["n"] == 1:
                # Simulate rild PID restart (1001 -> 1099).
                shutil.rmtree(self.proc_root / "1001")
                _write_fake_proc_entry(self.proc_root, 1099, "rild", "/vendor/bin/rild")
            elif sleep_calls["n"] == 2:
                # Simulate unexpected /dev/diag holder appearing.
                _write_fake_proc_entry(
                    self.proc_root,
                    3001,
                    "rogue",
                    "/tmp/rogue",
                    fds=[("4", str(self.diag_file))],
                )

        cfg = modem_probe.ProbeConfig(
            lockfile=str(self.tmpdir / "modem.lock"),
            report_path=str(self.tmpdir / "modem_ctrl_lab_report.json"),
            smd_globs=(str(self.tmpdir / "none_smd*"),),
            qmux_socket_globs=(str(self.tmpdir / "none_qmux*"),),
            proc_root=str(self.proc_root),
            diag_path=str(self.diag_file),
            soak_minutes=30.0,
            poll_interval_s=600.0,
        )
        probe = modem_probe.ModemCtrlProbe(
            cfg,
            env={"DECK_LAB_MODEM_PROBE": "1"},
            sample_fn=lambda: {
                "ts": "2026-12-20T00:00:00Z",
                "production_rss_mb": 100.0,
                "lab_rss_mb": 10.0,
                "total_rss_mb": 110.0,
                "mem_available_mb": 900.0,
                "process_count": 3,
            },
            oom_fn=lambda: {"accessible": True, "oom_events": []},
            clock_fn=clock.monotonic,
            sleep_fn=_sleep_and_mutate,
        )
        code, report = probe.run()
        self.assertEqual(code, 0)
        soak = report["soak"]
        self.assertEqual(soak["status"], "FAIL")
        self.assertGreaterEqual(soak["rild_qmuxd_restarts"], 1)
        self.assertGreaterEqual(soak["diag_interference_events"], 1)
        self.assertTrue((self.tmpdir / "latest_soak.json").is_file())

        g2 = modem_gates.evaluate_gate_2(self.tmpdir)
        self.assertEqual(g2["status"], "FAIL")
        self.assertIn("rild_qmuxd_restarts", g2["reason"])
        self.assertIn("diag_interference_events", g2["reason"])

    def test_modem_gates_pass_on_compliant_artifacts(self) -> None:
        soak_ok = {
            "status": "PASS",
            "elapsed_sec": 1800.0,
            "duration_nominal_sec": 1800.0,
            "peak_total_rss_mb": 150.0,
            "new_oom_events": [],
            "rild_qmuxd_restarts": 0,
            "diag_interference_events": 0,
            "verified_live_dms_or_nas": True,
            "cold_reboot_verified": True,
        }
        (self.tmpdir / "latest_soak.json").write_text(json.dumps(soak_ok), encoding="utf-8")
        res = modem_gates.evaluate_all_gates(self.tmpdir)
        self.assertTrue(res["graduation_ready"])
        self.assertEqual(res["gates"][0]["status"], "PASS")
        self.assertEqual(res["gates"][1]["status"], "PASS")
        self.assertEqual(res["gates"][2]["status"], "PASS")
        self.assertEqual(res["gates"][3]["status"], "READY")


class TestStandaloneDiagSoakAndGates(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="diag_soak_test_"))
        self.diag_file = self.tmpdir / "diag"
        self.diag_file.write_text("", encoding="utf-8")
        self.ring_dir = self.tmpdir / "ring"
        self.proc_root = self.tmpdir / "proc"
        self.proc_root.mkdir()
        self.port = self._free_port()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    @staticmethod
    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])

    def _make_fake_bridge_and_qcsuper(
        self,
        *,
        bridge_emit_eio: bool = False,
        qcsuper_emit_einval: bool = False,
    ) -> Tuple[str, str]:
        bridge_src = self.tmpdir / "fake_bridge.py"
        extra_bridge_line = 'print("diag read failed: EIO (errno=5)", flush=True)\n' if bridge_emit_eio else ""
        bridge_src.write_text(
            f"#!{sys.executable}\n"
            "import socket, time\n"
            f"s = socket.socket()\n"
            "s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
            f"s.bind(('127.0.0.1', {self.port}))\n"
            "s.listen(5)\n"
            "print('Connection to Diag established', flush=True)\n"
            f"{extra_bridge_line}"
            "time.sleep(10)\n",
            encoding="utf-8",
        )
        os.chmod(bridge_src, 0o700)

        # Build a valid minimal DLF containing 0xB0C0 and 0xB112 frames.
        def _dlf_rec(log_code: int, payload: bytes) -> bytes:
            length = 12 + len(payload)
            return struct.pack("<HHQ", length, log_code, 0) + payload

        rrc_rec = _dlf_rec(diag_probe.LOG_LTE_RRC_OTA, b"\x01\x02\x03\x04")
        phy_payload = bytearray(20)
        phy_payload[diag_probe.PHY_RSSI_OFFSET] = (-85) & 0xFF
        phy_rec = _dlf_rec(diag_probe.LOG_PHY_SERVING_RSSI, bytes(phy_payload))
        dlf_hex = (rrc_rec + phy_rec).hex()

        qc_err_line = '    print("QCSuper error: EINVAL (Invalid argument)", flush=True)\n' if qcsuper_emit_einval else ""
        qc_script = self.tmpdir / "fake_qcsuper.py"
        qc_script.write_text(
            "import sys, time\n"
            "args = sys.argv[1:]\n"
            "if '--info' in args:\n"
            "    print('MSM8953 MPSS.TA.2.3', flush=True)\n"
            "    sys.exit(0)\n"
            "if '--dlf-dump' in args:\n"
            "    dlf_path = args[args.index('--dlf-dump') + 1]\n"
            "    pcap_path = args[args.index('--pcap-dump') + 1]\n"
            f"    open(dlf_path, 'wb').write(bytes.fromhex('{dlf_hex}'))\n"
            "    open(pcap_path, 'wb').write(b'pcap')\n"
            f"{qc_err_line}"
            "    time.sleep(0.1)\n"
            "    sys.exit(0)\n",
            encoding="utf-8",
        )
        return str(bridge_src), str(qc_script)

    def test_eio_einval_and_rss_reject_pass_and_gates_evaluate(self) -> None:
        # 1. Both adb_bridge EIO and QCSuper EINVAL must be counted and reject PASS.
        bridge_src, qc_script = self._make_fake_bridge_and_qcsuper(
            bridge_emit_eio=True,
            qcsuper_emit_einval=True,
        )
        cfg = diag_probe.ProbeConfig(
            diag_path=str(self.diag_file),
            lockfile=str(self.tmpdir / "diag.lock"),
            report_path=str(self.tmpdir / "diag_lab_report.json"),
            bridge_src=bridge_src,
            bridge_dst=str(self.tmpdir / "staged" / "adb_bridge"),
            qcsuper_script=qc_script,
            ring_dir=str(self.ring_dir),
            tcp_port=self.port,
            capture_seconds=0.3,
            enable_iptables_guard=False,
            proc_root=str(self.proc_root),
            log_dir=str(self.tmpdir),
        )
        runner = diag_probe.StandaloneDiagProbe(
            cfg,
            env={"DECK_LAB_STANDALONE_DIAG": "1"},
            rss_sampler=lambda: (120.0, {"1:test": 120.0}),
            oom_fn=lambda: {"accessible": True, "oom_events": []},
        )
        code, report = runner.run()
        self.assertEqual(code, 1)
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], "EIO_EINVAL_ERRORS_DETECTED")
        self.assertEqual(report["eio_einval"]["bridge_count"], 1)
        self.assertEqual(report["eio_einval"]["qcsuper_count"], 1)
        self.assertEqual(report["eio_einval"]["count"], 2)
        self.assertTrue((self.tmpdir / "latest_soak.json").is_file())

        # 2. RSS >= 350 MB must also reject PASS.
        bridge_clean, qc_clean = self._make_fake_bridge_and_qcsuper(
            bridge_emit_eio=False,
            qcsuper_emit_einval=False,
        )
        cfg_rss = diag_probe.ProbeConfig(
            diag_path=str(self.diag_file),
            lockfile=str(self.tmpdir / "diag.lock"),
            report_path=str(self.tmpdir / "diag_lab_report.json"),
            bridge_src=bridge_clean,
            bridge_dst=str(self.tmpdir / "staged2" / "adb_bridge"),
            qcsuper_script=qc_clean,
            ring_dir=str(self.tmpdir / "ring2"),
            tcp_port=self._free_port(),
            capture_seconds=0.3,
            enable_iptables_guard=False,
            proc_root=str(self.proc_root),
            log_dir=str(self.tmpdir),
        )
        # Re-bind bridge script to cfg_rss.tcp_port.
        self.port = cfg_rss.tcp_port
        bridge_clean, qc_clean = self._make_fake_bridge_and_qcsuper(
            bridge_emit_eio=False,
            qcsuper_emit_einval=False,
        )
        cfg_rss.bridge_src = bridge_clean
        cfg_rss.qcsuper_script = qc_clean
        runner_rss = diag_probe.StandaloneDiagProbe(
            cfg_rss,
            env={"DECK_LAB_STANDALONE_DIAG": "1"},
            rss_sampler=lambda: (365.0, {"1:big": 365.0}),
            oom_fn=lambda: {"accessible": True, "oom_events": []},
        )
        code_rss, report_rss = runner_rss.run()
        self.assertEqual(code_rss, 1)
        self.assertEqual(report_rss["status"], "FAIL")
        self.assertEqual(report_rss["reason"], "RSS_BUDGET_EXCEEDED")
        self.assertEqual(report_rss["rss"]["peak_total_rss_mb"], 365.0)

        # 3. Gate evaluator passes on compliant 30-minute soak artifact.
        compliant_soak = {
            "status": "PASS",
            "elapsed_sec": 1800.0,
            "duration_nominal_sec": 1800.0,
            "peak_total_rss_mb": 210.0,
            "new_oom_events": [],
            "eio_einval_errors": 0,
            "dms_verified": True,
            "frames": {"rrc_mib_0xb0c0": 10, "phy_rssi_0xb112": 20},
            "loopback_bind_verified": True,
            "cold_reboot_verified": True,
        }
        (self.tmpdir / "latest_soak.json").write_text(
            json.dumps(compliant_soak), encoding="utf-8"
        )
        gate_res = diag_probe.evaluate_all_gates(self.tmpdir)
        self.assertTrue(gate_res["graduation_ready"])
        self.assertEqual(gate_res["gates"][0]["status"], "PASS")
        self.assertEqual(gate_res["gates"][1]["status"], "PASS")
        self.assertEqual(gate_res["gates"][2]["status"], "PASS")
        self.assertEqual(gate_res["gates"][3]["status"], "READY")


if __name__ == "__main__":
    unittest.main()
