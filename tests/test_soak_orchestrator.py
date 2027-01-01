#!/usr/bin/env python3
"""Unit tests for deck/lab/soak_orchestrator.py and minimal probe soak patches."""

from __future__ import annotations

import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab import net_mesh_probe, soak_orchestrator, standalone_diag_probe
from deck.lab.gnss_probe import gates as gnss_gates
from deck.lab.net_mesh_probe import htb_qos as net_htb_qos
from deck.lab.net_mesh_probe import probe as net_mesh_cli
from deck.lab.runtime import write_json_atomic


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, float(seconds))


class _FakePopen:
    """Controllable subprocess.Popen stub for unit testing soak loops."""

    def __init__(
        self,
        cmd: Sequence[str],
        *,
        polls_before_exit: int = 3,
        returncode: int = 0,
        on_finish: Optional[Any] = None,
        env: Optional[Dict[str, str]] = None,
    ) -> None:
        self.cmd = list(cmd)
        self.env = dict(env or {})
        self.pid = 42424
        self.stdin = None
        self.stdout = None
        self.stderr = None
        self._polls_remaining = polls_before_exit
        self._returncode = returncode
        self._exited = False
        self._on_finish = on_finish
        self.terminated = False

    def poll(self) -> Optional[int]:
        if self._exited:
            return self._returncode
        if self._polls_remaining <= 0:
            self._exited = True
            if self._on_finish is not None:
                self._on_finish()
            return self._returncode
        self._polls_remaining -= 1
        return None

    def terminate(self) -> None:
        self.terminated = True
        self._exited = True
        self._returncode = -15

    def kill(self) -> None:
        self.terminated = True
        self._exited = True
        self._returncode = -9

    def wait(self, timeout: Optional[float] = None) -> int:
        self._exited = True
        return self._returncode


def _make_fake_proc(
    proc_root: Path,
    procs: Dict[int, Tuple[str, List[str], Dict[str, str]]],
) -> None:
    """Populate a fake /proc tree with comm, cmdline, status, and fd symlinks."""
    if proc_root.exists():
        shutil.rmtree(proc_root)
    proc_root.mkdir(parents=True, exist_ok=True)
    for pid, (comm, argv, fds) in procs.items():
        pdir = proc_root / str(pid)
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "comm").write_text(comm + "\n", encoding="utf-8")
        (pdir / "cmdline").write_bytes(
            b"\0".join(tok.encode("utf-8") for tok in argv) + b"\0"
        )
        (pdir / "status").write_text(
            f"Name:\t{comm}\nVmRSS:\t20480 kB\n", encoding="utf-8"
        )
        fd_dir = pdir / "fd"
        fd_dir.mkdir(exist_ok=True)
        for fd_name, target in fds.items():
            os.symlink(target, fd_dir / fd_name)


def _healthy_soak_payload(
    module: str,
    *,
    duration_sec: float = 1800.0,
    peak_rss_mb: float = 142.5,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "schema_version": 1,
        "module": module,
        "ts_start": "2027-01-01T00:00:00Z",
        "ts_end": "2027-01-01T00:30:00Z",
        "status": "PASS",
        "reason": "soak passed",
        "rss_budget_mb": 350.0,
        "peak_total_rss_mb": peak_rss_mb,
        "peak_lab_rss_mb": 22.0,
        "samples_count": 30,
        "interval_sec": 60.0,
        "duration_nominal_sec": duration_sec,
        "elapsed_sec": duration_sec,
        "dmesg_accessible": True,
        "new_oom_count": 0,
        "new_oom_events": [],
        "production_restarts": {
            "deck_server.py": 0,
            "rf_collector.py": 0,
            "lte_watch.py": 0,
        },
        "restarted_processes": [],
        "dead_processes": [],
    }
    if extra:
        payload.update(extra)
    return payload


class TestSoakOrchestratorAdapters(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="soak_orch_test_"))
        self.proc_root = self.tmpdir / "proc"
        _make_fake_proc(
            self.proc_root,
            {
                101: ("python3", ["python3", "deck/deck_server.py"], {}),
                102: ("python3", ["python3", "deck/rf_collector.py"], {}),
                103: ("python3", ["python3", "deck/lte_watch.py"], {}),
            },
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_gnss_probe_soak_writes_latest_soak_and_passes_gate2(self) -> None:
        out_dir = self.tmpdir / "gnss_probe"
        clock = _FakeClock()
        captured_cmds: List[List[str]] = []
        captured_envs: List[Dict[str, str]] = []

        def fake_popen(cmd: Sequence[str], **kwargs: Any) -> _FakePopen:
            captured_cmds.append(list(cmd))
            captured_envs.append(dict(kwargs.get("env") or {}))

            def _on_done() -> None:
                write_json_atomic(
                    out_dir / "latest_probe.json",
                    {"state": "LIVE_USB_NMEA", "reason": "capture_complete"},
                )

            return _FakePopen(cmd, polls_before_exit=20, returncode=0, on_finish=_on_done)

        cfg = soak_orchestrator.SoakConfig(
            module="gnss_probe",
            duration_minutes=20.0,
            interval_sec=60.0,
            out_dir=out_dir,
            proc_root=str(self.proc_root),
            install_signals=False,
        )
        # Ensure opt-in env is NOT injected when absent in caller env
        report = soak_orchestrator.run_module_soak(
            cfg,
            env={"PATH": os.environ.get("PATH", "")},
            popen_fn=fake_popen,
            oom_fn=lambda: {"accessible": True, "oom_events": [], "oom_count": 0},
            rss_fn=lambda **kw: (128.4, {"101:deck_server.py": 110.0, "200:gnss_probe/probe.py": 18.4}),
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )

        self.assertEqual(len(captured_cmds), 1)
        self.assertIn("--capture-seconds", captured_cmds[0])
        self.assertIn("1200.0", captured_cmds[0])
        self.assertNotIn("DECK_LAB_GNSS_PROBE", captured_envs[0])
        self.assertEqual(report["status"], "PASS")
        self.assertGreaterEqual(report["elapsed_sec"], 1200.0)
        self.assertTrue((out_dir / "latest_soak.json").is_file())

        # Verify deck/lab/gnss_probe/gates.py Gate 2 passes on the generated latest_soak.json!
        gate2 = gnss_gates.evaluate_gate_2(out_dir)
        self.assertEqual(gate2["status"], "PASS", msg=str(gate2))

    def test_net_mesh_probe_soak_hold_and_p95_patches(self) -> None:
        # 1. Non-soak still rejects > 300s; soak_hold permits up to 1800s and rejects > 1800s
        ok_301, _ = net_mesh_cli.validate_duration(301, soak_hold=False)
        self.assertFalse(ok_301)
        ok_1800, _ = net_mesh_cli.validate_duration(1800, soak_hold=True)
        self.assertTrue(ok_1800)
        ok_1801, _ = net_mesh_cli.validate_duration(1801, soak_hold=True)
        self.assertFalse(ok_1801)

        # 2. htb_qos enforces shaped p95 < 100.0 ms
        both_nonzero = (
            "class htb 1:10 parent 1:1 dev wg-lab0 prio 1 rate 4Mbit ceil 10Mbit\n"
            " Sent 4096 bytes 12 pkt (dropped 0, overlimits 0 requeues 0)\n"
            "class htb 1:20 parent 1:1 dev wg-lab0 prio 3 rate 2Mbit ceil 6Mbit\n"
            " Sent 65536 bytes 50 pkt (dropped 0, overlimits 1 requeues 0)\n"
        )

        def fake_cmd(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
            joined = " ".join(cmd)
            if "route get" in joined:
                return 0, "10.99.77.2 dev wg-lab0 src 10.99.77.1", ""
            if "qdisc show" in joined:
                return 0, "qdisc noqueue 0: root refcnt 2", ""
            if "class show" in joined:
                return 0, both_nonzero, ""
            return 0, "", ""

        res_slow = net_htb_qos.run_htb_stage2(
            target_iface="wg-lab0",
            control_url="http://10.99.77.2:8400/api/meta",
            which_fn=lambda tool: f"/sbin/{tool}",
            run_cmd=fake_cmd,
            phase_runner=lambda **_kw: {
                "status": "OK",
                "reason": "OK",
                "rtt_ms": {"min": 50.0, "p50": 80.0, "p95": 115.2, "max": 130.0},
            },
        )
        self.assertEqual(res_slow["status"], "STANDBY")
        self.assertEqual(res_slow["reason"], net_mesh_probe.STANDBY_HTB_P95_EXCEEDED)
        self.assertFalse(res_slow["p95_check_passed"])

        res_fast = net_htb_qos.run_htb_stage2(
            target_iface="wg-lab0",
            control_url="http://10.99.77.2:8400/api/meta",
            which_fn=lambda tool: f"/sbin/{tool}",
            run_cmd=fake_cmd,
            phase_runner=lambda **_kw: {
                "status": "OK",
                "reason": "OK",
                "rtt_ms": {"min": 4.0, "p50": 8.0, "p95": 19.4, "max": 25.0},
            },
        )
        self.assertEqual(res_fast["status"], "VERIFIED")
        self.assertTrue(res_fast["p95_check_passed"])

        # 3. run_probe soak_hold holds single persistent interface for 1800s without recreating
        clock = _FakeClock()
        wg_calls = 0
        htb_calls = 0

        def counting_wg(**_kw: Any) -> Dict[str, Any]:
            nonlocal wg_calls
            wg_calls += 1
            return {"status": "VERIFIED", "reason": "OK"}

        def counting_htb(**_kw: Any) -> Dict[str, Any]:
            nonlocal htb_calls
            htb_calls += 1
            return {"status": "VERIFIED", "reason": "OK"}

        fake_diag = self.tmpdir / "diag"
        fake_diag.write_text("diag", encoding="utf-8")
        cfg = net_mesh_cli.ProbeConfig(
            stage2_active=True,
            soak_hold=True,
            duration_s=1800,
            diag_path=str(fake_diag),
            install_signals=False,
            enable_watchdog=False,
        )
        probe_res = net_mesh_cli.run_probe(
            cfg,
            env={
                "DECK_LAB_RUNTIME_ROOT": str(self.tmpdir),
                net_mesh_probe.ENV_OPT_IN: "1",
            },
            which_fn=lambda tool: f"/sbin/{tool}",
            run_cmd=lambda _cmd, _t: (0, "", ""),
            netlink_probe_fn=lambda: {
                "available": True,
                "status": "OK",
                "reason": "OK",
                "family_id": 25,
                "family_name": "wireguard",
                "detail": "ok",
            },
            deck_probe_fn=lambda **_kw: {"reachable": True, "status": 200},
            wg_runner=counting_wg,
            htb_runner=counting_htb,
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )
        self.assertEqual(wg_calls, 1)
        self.assertEqual(htb_calls, 1)
        self.assertTrue(probe_res["stage2"]["soak_hold"])
        self.assertGreaterEqual(probe_res["stage2"]["soak_hold_elapsed_s"], 1800.0)

    def test_net_mesh_orchestrator_detects_netd_reset(self) -> None:
        out_dir = self.tmpdir / "net_mesh_probe"
        clock = _FakeClock()
        captured_cmds: List[List[str]] = []
        poll_idx = {"n": 0}

        def fake_run_cmd(cmd: Sequence[str], _timeout: float) -> Tuple[int, str, str]:
            joined = " ".join(cmd)
            if joined.startswith("ip route"):
                poll_idx["n"] += 1
                # Drop route on poll #2 to simulate an Android netd reset!
                if poll_idx["n"] == 2:
                    return 0, "default via 192.168.1.1 dev wlan0\n", ""
                return 0, "10.99.77.0/30 dev wg-lab0 proto kernel scope link src 10.99.77.1\n", ""
            if joined.startswith("tc qdisc"):
                if poll_idx["n"] == 2:
                    return 0, "qdisc noqueue 0: root refcnt 2\n", ""
                return 0, "qdisc htb 1: root refcnt 2 r2q 10 default 0x20\n", ""
            return 0, "", ""

        def fake_popen(cmd: Sequence[str], **kwargs: Any) -> _FakePopen:
            captured_cmds.append(list(cmd))

            def _on_done() -> None:
                write_json_atomic(
                    out_dir / "net_mesh_probe_report.json",
                    {
                        "status": "VERIFIED",
                        "stage2": {
                            "wireguard": {"status": "VERIFIED"},
                            "htb_qos": {
                                "status": "VERIFIED",
                                "shaped": {"status": "OK", "rtt_ms": {"p95": 18.5}},
                            },
                        },
                    },
                )

            return _FakePopen(cmd, polls_before_exit=4, returncode=0, on_finish=_on_done)

        cfg = soak_orchestrator.SoakConfig(
            module="net_mesh_probe",
            duration_minutes=30.0,
            interval_sec=450.0,
            out_dir=out_dir,
            proc_root=str(self.proc_root),
            install_signals=False,
        )
        report = soak_orchestrator.run_module_soak(
            cfg,
            env={},
            popen_fn=fake_popen,
            run_cmd=fake_run_cmd,
            oom_fn=lambda: {"accessible": True, "oom_events": [], "oom_count": 0},
            rss_fn=lambda **kw: (115.0, {"101:deck_server.py": 100.0, "201:net_mesh_probe/probe.py": 15.0}),
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )
        self.assertEqual(len(captured_cmds), 1)
        self.assertIn("--soak-hold", captured_cmds[0])
        self.assertIn("1800", captured_cmds[0])
        self.assertEqual(report["netd_route_resets"], 1)
        self.assertEqual(report["netd_qdisc_resets"], 1)
        self.assertEqual(report["netd_resets"], 2)
        self.assertEqual(report["status"], "FAIL")

    def test_modem_ctrl_periodic_soak_tracks_daemons_and_diag_interference(self) -> None:
        out_dir = self.tmpdir / "modem_ctrl_probe"
        clock = _FakeClock()
        diag_path = str(self.tmpdir / "fake_diag")
        Path(diag_path).write_text("diag", encoding="utf-8")

        tick_count = {"n": 0}

        # Initial /proc: rild=501, qmuxd=502, lte_watch holding diag
        _make_fake_proc(
            self.proc_root,
            {
                101: ("python3", ["python3", "deck/deck_server.py"], {}),
                102: ("python3", ["python3", "deck/rf_collector.py"], {}),
                103: ("python3", ["python3", "deck/lte_watch.py"], {"3": diag_path}),
                501: ("rild", ["/vendor/bin/hw/rild"], {}),
                502: ("qmuxd", ["/vendor/bin/qmuxd"], {}),
            },
        )

        def fake_popen(cmd: Sequence[str], **kwargs: Any) -> _FakePopen:
            tick_count["n"] += 1
            if tick_count["n"] == 2:
                # Simulate rild restarting (501 -> 599) and an intruder opening /dev/diag
                _make_fake_proc(
                    self.proc_root,
                    {
                        101: ("python3", ["python3", "deck/deck_server.py"], {}),
                        102: ("python3", ["python3", "deck/rf_collector.py"], {}),
                        103: ("python3", ["python3", "deck/lte_watch.py"], {"3": diag_path}),
                        599: ("rild", ["/vendor/bin/hw/rild"], {}),
                        502: ("qmuxd", ["/vendor/bin/qmuxd"], {}),
                        777: ("rogue", ["/tmp/rogue"], {"4": diag_path}),
                    },
                )

            def _on_done() -> None:
                write_json_atomic(
                    out_dir / "modem_ctrl_lab_report.json",
                    {"status": "PASS", "verified_channels": ["/dev/smdcntl0"]},
                )

            return _FakePopen(cmd, polls_before_exit=0, returncode=0, on_finish=_on_done)

        cfg = soak_orchestrator.SoakConfig(
            module="modem_ctrl_probe",
            duration_minutes=30.0,
            interval_sec=600.0,
            out_dir=out_dir,
            proc_root=str(self.proc_root),
            diag_path=diag_path,
            install_signals=False,
        )
        report = soak_orchestrator.run_module_soak(
            cfg,
            env={},
            popen_fn=fake_popen,
            oom_fn=lambda: {"accessible": True, "oom_events": [], "oom_count": 0},
            rss_fn=lambda **kw: (120.0, {"101:deck_server.py": 110.0, "300:modem_ctrl_probe/probe.py": 10.0}),
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )
        self.assertGreaterEqual(report["probe_invocations"], 3)
        self.assertEqual(report["rild_qmuxd_restarts"], 1)
        self.assertEqual(report["diag_interference_events"], 1)
        self.assertEqual(report["status"], "FAIL")

    def test_standalone_diag_logs_adb_bridge_output_and_scans_eio_einval(self) -> None:
        # 1. Verify StandaloneDiagProbe._wait_for_bridge_ready persists adb_bridge output to a file
        log_dir = self.tmpdir / "diag_logs"
        diag_cfg = standalone_diag_probe.ProbeConfig(
            ring_dir=str(self.tmpdir / "ring"),
            log_dir=str(log_dir),
            bridge_ready_timeout=3.0,
            enable_iptables_guard=False,
        )
        probe_obj = standalone_diag_probe.StandaloneDiagProbe(diag_cfg, env={})
        bridge_proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys, time; print('Connection to Diag established', flush=True); print('diag read failed: EIO', file=sys.stderr, flush=True); time.sleep(0.5)",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        probe_obj._register_child(bridge_proc)
        try:
            ready = probe_obj._wait_for_bridge_ready(bridge_proc)
            self.assertTrue(ready)
            bridge_proc.wait(timeout=3.0)
        finally:
            probe_obj._cleanup_children()

        self.assertIsNotNone(probe_obj._bridge_log_path)
        assert probe_obj._bridge_log_path is not None
        log_text = Path(probe_obj._bridge_log_path).read_text(encoding="utf-8")
        self.assertIn("Connection to Diag established", log_text)
        self.assertIn("EIO", log_text)

        # 2. Verify orchestrator scans both adb_bridge and QCSuper logs for EIO/EINVAL
        out_dir = self.tmpdir / "standalone_diag_probe"
        clock = _FakeClock()

        def fake_popen(cmd: Sequence[str], **kwargs: Any) -> _FakePopen:
            def _on_done() -> None:
                (out_dir / "logs").mkdir(parents=True, exist_ok=True)
                bridge_log = out_dir / "logs" / "adb_bridge_20270101_000000.log"
                bridge_log.write_text(
                    "Connection to Diag established\nread(/dev/diag): EINVAL\n",
                    encoding="utf-8",
                )
                qc_log = out_dir / "logs" / "qcsuper_20270101_000000_0.log"
                qc_log.write_text(
                    "INFO connected\nERROR Input/output error (EIO)\n",
                    encoding="utf-8",
                )
                write_json_atomic(
                    out_dir / "diag_lab_report.json",
                    {
                        "status": "PASS",
                        "bridge_log_path": str(bridge_log),
                        "dms_info": {"verified": True},
                        "frames": {"rrc_mib_0xb0c0": 10, "phy_rssi_0xb112": 10},
                    },
                )

            return _FakePopen(cmd, polls_before_exit=2, returncode=0, on_finish=_on_done)

        cfg = soak_orchestrator.SoakConfig(
            module="standalone_diag_probe",
            duration_minutes=30.0,
            interval_sec=900.0,
            out_dir=out_dir,
            proc_root=str(self.proc_root),
            install_signals=False,
        )
        report = soak_orchestrator.run_module_soak(
            cfg,
            env={},
            popen_fn=fake_popen,
            oom_fn=lambda: {"accessible": True, "oom_events": [], "oom_count": 0},
            rss_fn=lambda **kw: (160.0, {"101:deck_server.py": 120.0, "400:adb_bridge": 40.0}),
            sleep_fn=clock.sleep,
            clock_fn=clock,
        )
        self.assertEqual(report["eio_einval_errors"], 2)
        self.assertEqual(report["status"], "FAIL")

    def test_evaluate_all_gates_pass_fail_and_pending(self) -> None:
        base = self.tmpdir / "eval_root"
        # 1. Empty directories -> all PENDING / blocked
        res_empty = soak_orchestrator.evaluate_all_modules(
            out_dirs={m: base / m for m in soak_orchestrator.SUPPORTED_MODULES}
        )
        self.assertFalse(res_empty["all_graduation_ready"])
        self.assertEqual(len(res_empty["summary"]["blocked_modules"]), 4)

        # 2. Populate passing artifacts for all four modules
        # gnss_probe
        gnss_dir = base / "gnss_probe"
        gnss_dir.mkdir(parents=True, exist_ok=True)
        with open(gnss_dir / "gnss_lab.jsonl", "w", encoding="utf-8") as fh:
            for idx in range(12):
                fh.write(
                    json.dumps(
                        {
                            "ts": 1700000000 + idx,
                            "fix_valid": True,
                            "lat": 37.7749,
                            "lon": -122.4194,
                            "alt": 15.0,
                            "sats": 8,
                            "cn0": 34.5,
                            "fix_quality": 1,
                            "fix_type": 3,
                            "state": "LIVE_USB_NMEA",
                            "synthetic": False,
                        }
                    )
                    + "\n"
                )
        with open(gnss_dir / "events.jsonl", "w", encoding="utf-8") as fh:
            for state in ("LIVE_USB_NMEA", "STANDBY_NO_USB_SERIAL", "LIVE_USB_NMEA"):
                fh.write(json.dumps({"ts": 1700000000, "state": state}) + "\n")
        write_json_atomic(
            gnss_dir / "status.json",
            {
                "state": "LIVE_USB_NMEA",
                "synthetic": False,
                "lat": 37.7749,
                "lon": -122.4194,
                "alt": 15.0,
                "sats": 8,
                "cn0": 34.5,
            },
        )
        write_json_atomic(
            gnss_dir / "modem_audit.json",
            {
                "audit_mode": "READ_ONLY",
                "diag_opened": False,
                "synthetic_rows": 0,
                "diag_gnss": {
                    "state": "STANDBY_DIAG_BUSY",
                    "diag_busy": True,
                    "probe_allowed_now": False,
                    "log_codes": [
                        {"code_int": 0x1476, "name": "GNSS_POSITION_REPORT"},
                        {"code_int": 0x1477, "name": "GNSS_MEASUREMENT_REPORT"},
                        {"code_int": 0x1478, "name": "GNSS_CLOCK_SV_REPORT"},
                    ],
                },
            },
        )
        write_json_atomic(
            gnss_dir / "latest_soak.json",
            _healthy_soak_payload("gnss_probe", duration_sec=1200.0),
        )

        # net_mesh_probe
        mesh_dir = base / "net_mesh_probe"
        write_json_atomic(
            mesh_dir / "net_mesh_probe_report.json",
            {
                "status": "VERIFIED",
                "reason": "OK",
                "stage2": {
                    "wireguard": {"status": "VERIFIED"},
                    "htb_qos": {
                        "status": "VERIFIED",
                        "shaped": {"status": "OK", "rtt_ms": {"p95": 14.2}},
                    },
                },
            },
        )
        write_json_atomic(
            mesh_dir / "latest_soak.json",
            _healthy_soak_payload(
                "net_mesh_probe",
                duration_sec=1800.0,
                extra={"netd_resets": 0, "shaped_p95_ms": 14.2},
            ),
        )

        # modem_ctrl_probe
        modem_dir = base / "modem_ctrl_probe"
        write_json_atomic(
            modem_dir / "modem_ctrl_lab_report.json",
            {"status": "PASS", "verified_channels": ["/dev/smdcntl0"]},
        )
        write_json_atomic(
            modem_dir / "latest_soak.json",
            _healthy_soak_payload(
                "modem_ctrl_probe",
                duration_sec=1800.0,
                extra={"rild_qmuxd_restarts": 0, "diag_interference_events": 0},
            ),
        )

        # standalone_diag_probe
        diag_dir = base / "standalone_diag_probe"
        write_json_atomic(
            diag_dir / "diag_lab_report.json",
            {
                "status": "PASS",
                "reason": "REAL_SIGNAL_VERIFIED",
                "dms_info": {"verified": True},
                "frames": {"rrc_mib_0xb0c0": 15, "phy_rssi_0xb112": 24},
            },
        )
        write_json_atomic(
            diag_dir / "latest_soak.json",
            _healthy_soak_payload(
                "standalone_diag_probe",
                duration_sec=1800.0,
                extra={"eio_einval_errors": 0},
            ),
        )

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = soak_orchestrator.main(
                ["--evaluate-all", "--out-dir", str(base), "--json"]
            )
        self.assertEqual(rc, 0, msg=buf.getvalue())
        parsed = json.loads(buf.getvalue())
        self.assertTrue(parsed["all_graduation_ready"])
        self.assertEqual(len(parsed["summary"]["ready_modules"]), 4)

        # 3. Verify threshold enforcement failures across modules
        # Break net_mesh_probe with netd_resets=1 and p95=120.0
        write_json_atomic(
            mesh_dir / "latest_soak.json",
            _healthy_soak_payload(
                "net_mesh_probe",
                duration_sec=1800.0,
                extra={"netd_resets": 1, "shaped_p95_ms": 120.0},
            ),
        )
        # Break modem_ctrl_probe with rild_qmuxd_restarts=1
        write_json_atomic(
            modem_dir / "latest_soak.json",
            _healthy_soak_payload(
                "modem_ctrl_probe",
                duration_sec=1800.0,
                extra={"rild_qmuxd_restarts": 1, "diag_interference_events": 0},
            ),
        )
        # Break standalone_diag_probe with eio_einval_errors=2
        write_json_atomic(
            diag_dir / "latest_soak.json",
            _healthy_soak_payload(
                "standalone_diag_probe",
                duration_sec=1800.0,
                extra={"eio_einval_errors": 2},
            ),
        )
        # Break gnss_probe with RSS >= 350 and OOM event
        write_json_atomic(
            gnss_dir / "latest_soak.json",
            _healthy_soak_payload(
                "gnss_probe",
                duration_sec=1200.0,
                peak_rss_mb=365.0,
                extra={"new_oom_count": 1, "new_oom_events": ["Out of memory: Killed process 999"]},
            ),
        )

        res_fail = soak_orchestrator.evaluate_all_modules(
            out_dirs={m: base / m for m in soak_orchestrator.SUPPORTED_MODULES}
        )
        self.assertFalse(res_fail["all_graduation_ready"])
        self.assertEqual(len(res_fail["summary"]["blocked_modules"]), 4)
        self.assertEqual(res_fail["modules"]["net_mesh_probe"]["gates"][1]["status"], "FAIL")
        self.assertEqual(res_fail["modules"]["modem_ctrl_probe"]["gates"][1]["status"], "FAIL")
        self.assertEqual(res_fail["modules"]["standalone_diag_probe"]["gates"][1]["status"], "FAIL")
        self.assertEqual(res_fail["modules"]["gnss_probe"]["gates"][1]["status"], "FAIL")

    def test_sigterm_cleanly_terminates_child_and_preserves_teardown(self) -> None:
        out_dir = self.tmpdir / "sig_test"
        started_marker = self.tmpdir / "child_started"
        teardown_marker = self.tmpdir / "child_teardown_ok"
        child_script = self.tmpdir / "mock_probe.py"
        child_script.write_text(
            f"""import signal, sys, time
from pathlib import Path
def _on_term(sig, _frame):
    Path({str(teardown_marker)!r}).write_text("clean_teardown\\n", encoding="utf-8")
    sys.exit(0)
signal.signal(signal.SIGTERM, _on_term)
Path({str(started_marker)!r}).write_text("started\\n", encoding="utf-8")
while True:
    time.sleep(0.05)
""",
            encoding="utf-8",
        )

        runner_script = self.tmpdir / "run_orch.py"
        runner_script.write_text(
            f"""import sys
from pathlib import Path
sys.path.insert(0, {str(REPO_ROOT)!r})
from deck.lab import soak_orchestrator
soak_orchestrator._probe_script_path = lambda _m: Path({str(child_script)!r})
cfg = soak_orchestrator.SoakConfig(
    module="gnss_probe",
    duration_minutes=1.0,
    interval_sec=0.1,
    out_dir=Path({str(out_dir)!r}),
    proc_root={str(self.proc_root)!r},
    install_signals=True,
)
soak_orchestrator.run_module_soak(
    cfg,
    oom_fn=lambda: {{"accessible": True, "oom_events": [], "oom_count": 0}},
    rss_fn=lambda **kw: (100.0, {{"101:deck_server.py": 100.0}}),
)
""",
            encoding="utf-8",
        )

        orch_proc = subprocess.Popen(
            [sys.executable, str(runner_script)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            while not started_marker.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(started_marker.exists(), "mock child probe did not start")

            orch_proc.send_signal(signal.SIGTERM)
            _, stderr = orch_proc.communicate(timeout=8.0)
            self.assertEqual(orch_proc.returncode, 0, msg=stderr)
        finally:
            if orch_proc.poll() is None:
                orch_proc.kill()
                orch_proc.wait(timeout=2.0)

        self.assertTrue(
            teardown_marker.exists(),
            "child probe teardown handler was not executed on SIGTERM",
        )
        soak_data = json.loads((out_dir / "latest_soak.json").read_text(encoding="utf-8"))
        self.assertEqual(soak_data["status"], "STOPPED")

    def test_direct_script_help_without_pythonpath(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "deck" / "lab" / "soak_orchestrator.py"), "--help"],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("--evaluate-all", proc.stdout)
        self.assertIn("--module", proc.stdout)


if __name__ == "__main__":
    unittest.main()
