#!/usr/bin/env python3
"""Two-stage isolated WireGuard, TUN, and HTB QoS lab probe orchestrator & CLI.

Stage 1 (default, strictly read-only):
- Inspects ``/dev/net/tun`` node presence, device numbers, and permissions.
- Queries Linux Generic Netlink for the ``wireguard`` family.
- Checks availability of ``ip``, ``tc``, ``wg``, and ``bridge``.
- Snapshots Android ``netd`` ``ip rule`` / ``ip route`` tables, ``tc qdisc show``,
  and Linux bridge visibility without modifying any live network state.

Stage 2 (active, gated by BOTH ``DECK_LAB_NET_MESH_PROBE=1`` AND
``--stage2-active`` with mandatory bounded deadman duration 1..300s):
- Acquires ``LabInstanceLock`` (exiting cleanly with ``STANDBY`` on contention).
- Captures pre-test non-interference snapshot (``rndis0`` ``10.77.77.2/24``,
  ``127.0.0.1:8400``, ``/dev/diag``).
- Arms ``TeardownManager`` (``atexit`` + ``SIGINT``/``SIGTERM`` + detached
  deadman watchdog subprocess).
- Brings up ephemeral ``wg-lab0`` on ``10.99.77.1/30`` and verifies a real
  WireGuard handshake with non-zero kernel RX/TX counters.
- Attaches a temporary HTB hierarchy on the opt-in target interface
  (``wg-lab0`` by default; ``wlan*``/``rmnet*`` forbidden; ``rndis0`` blocked
  unless ``--allow-rndis-qdisc``) and measures real control-plane ``:8400`` RTT
  and bulk throughput.
- Tears down all ephemeral interfaces, HTB qdiscs, and ``0600`` keys, verifies
  zero stale artifacts remain, and runs post-test non-interference checks.
- Persists structured JSON report and size-capped JSONL logs (default 10 MiB)
  via ``RotatingJsonlWriter`` under ``/data/local/lab/net_mesh_probe/``.
"""

from __future__ import annotations

import argparse
import dataclasses
import inspect
import json
import os
import shutil
import sys
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

if __package__ in (None, ""):  # pragma: no cover - direct chroot script execution
    _pkg_dir = os.path.dirname(os.path.abspath(__file__))
    _lab_dir = os.path.dirname(_pkg_dir)
    _repo_root = os.path.dirname(os.path.dirname(_lab_dir))
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)
    from deck.lab.net_mesh_probe import (
        DEFAULT_DURATION_S,
        DEFAULT_JSONL_CAP_BYTES,
        DEFAULT_JSONL_PATH,
        DEFAULT_KEY_DIR,
        DEFAULT_LOCKFILE,
        DEFAULT_REPORT_PATH,
        DEFAULT_SOAK_DURATION_S,
        DEFAULT_SOAK_INTERVAL_S,
        DEFAULT_TUN_PATH,
        DEFAULT_WG_IFACE,
        DEFAULT_WG_LOCAL_CIDR,
        DEFAULT_WG_LOCAL_PORT,
        DEFAULT_WG_PEER_CIDR,
        DEFAULT_WG_PEER_IFACE,
        DEFAULT_WG_PEER_PORT,
        ENV_OPT_IN,
        EXPECTED_DECK_HOST,
        EXPECTED_DECK_PORT,
        EXPECTED_DIAG_PATH,
        EXPECTED_RNDIS_CIDR,
        EXPECTED_RNDIS_IFACE,
        GRADUATION_CRITERIA,
        LabInstanceLock,
        MAX_DURATION_S,
        MAX_SOAK_DURATION_S,
        MIN_DURATION_S,
        MODULE_NAME,
        RSS_BUDGET_MB,
        RotatingJsonlWriter,
        STANDBY_INVALID_DURATION,
        STANDBY_OPT_IN_REQUIRED,
        STANDBY_STAGE2_FLAG_REQUIRED,
        UNVERIFIED_HARDWARE_ASSUMPTIONS,
        lab_runtime_dir,
        lab_runtime_path,
    )
    from deck.lab.soak import (
        DEFAULT_PRODUCTION_PROC_PATTERNS,
        check_dmesg_oom,
        run_soak,
        sample_combined_rss,
    )
    from deck.lab.net_mesh_probe.capabilities import (
        CommandRunner,
        default_run_command,
        probe_wireguard_netlink,
        run_stage1_capabilities,
    )
    from deck.lab.net_mesh_probe.htb_qos import (
        measure_control_and_bulk_phase,
        run_htb_stage2,
        validate_htb_target_interface,
    )
    from deck.lab.net_mesh_probe.non_interference import (
        capture_non_interference_snapshot,
        compare_non_interference,
        snapshot_deck_server,
    )
    from deck.lab.net_mesh_probe.teardown import TeardownManager, TeardownPlan
    from deck.lab.net_mesh_probe.wireguard import default_peer_netns_name, run_wireguard_stage2
else:
    from . import (
        DEFAULT_DURATION_S,
        DEFAULT_JSONL_CAP_BYTES,
        DEFAULT_JSONL_PATH,
        DEFAULT_KEY_DIR,
        DEFAULT_LOCKFILE,
        DEFAULT_REPORT_PATH,
        DEFAULT_SOAK_DURATION_S,
        DEFAULT_SOAK_INTERVAL_S,
        DEFAULT_TUN_PATH,
        DEFAULT_WG_IFACE,
        DEFAULT_WG_LOCAL_CIDR,
        DEFAULT_WG_LOCAL_PORT,
        DEFAULT_WG_PEER_CIDR,
        DEFAULT_WG_PEER_IFACE,
        DEFAULT_WG_PEER_PORT,
        ENV_OPT_IN,
        EXPECTED_DECK_HOST,
        EXPECTED_DECK_PORT,
        EXPECTED_DIAG_PATH,
        EXPECTED_RNDIS_CIDR,
        EXPECTED_RNDIS_IFACE,
        GRADUATION_CRITERIA,
        LabInstanceLock,
        MAX_DURATION_S,
        MAX_SOAK_DURATION_S,
        MIN_DURATION_S,
        MODULE_NAME,
        RSS_BUDGET_MB,
        RotatingJsonlWriter,
        STANDBY_INVALID_DURATION,
        STANDBY_OPT_IN_REQUIRED,
        STANDBY_STAGE2_FLAG_REQUIRED,
        UNVERIFIED_HARDWARE_ASSUMPTIONS,
        lab_runtime_dir,
        lab_runtime_path,
    )
    from ..soak import (
        DEFAULT_PRODUCTION_PROC_PATTERNS,
        check_dmesg_oom,
        run_soak,
        sample_combined_rss,
    )
    from .capabilities import (
        CommandRunner,
        default_run_command,
        probe_wireguard_netlink,
        run_stage1_capabilities,
    )
    from .htb_qos import (
        measure_control_and_bulk_phase,
        run_htb_stage2,
        validate_htb_target_interface,
    )
    from .non_interference import (
        capture_non_interference_snapshot,
        compare_non_interference,
        snapshot_deck_server,
    )
    from .teardown import TeardownManager, TeardownPlan
    from .wireguard import default_peer_netns_name, run_wireguard_stage2


def _utc_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def is_env_opt_in_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True only when ``DECK_LAB_NET_MESH_PROBE`` is explicitly set to ``'1'``."""
    source = os.environ if env is None else env
    return source.get(ENV_OPT_IN, "").strip() == "1"


def validate_duration(
    duration_s: float,
    *,
    soak_mode: bool = False,
) -> Tuple[bool, str]:
    """Validate deadman duration (1..300s for Stage 2, 1..1800s for explicit soak mode)."""
    max_allowed = MAX_SOAK_DURATION_S if soak_mode else MAX_DURATION_S
    try:
        val = float(duration_s)
    except (TypeError, ValueError):
        return False, f"{STANDBY_INVALID_DURATION}:non_numeric"
    if val < MIN_DURATION_S or val > max_allowed:
        return (
            False,
            f"{STANDBY_INVALID_DURATION}:must_be_between_{MIN_DURATION_S}_and_{max_allowed}s",
        )
    return True, "OK"


def check_netd_state(
    *,
    wg_iface: str,
    htb_target: str,
    ip_path: str = "ip",
    tc_path: str = "tc",
    run_cmd: CommandRunner = default_run_command,
) -> Dict[str, Any]:
    """Poll ``ip route`` and ``tc qdisc show`` to detect Android ``netd`` resets."""
    r_rc, r_out, r_err = run_cmd([ip_path, "route", "show", "dev", wg_iface], 5.0)
    route_present = r_rc == 0 and bool(r_out.strip())

    q_rc, q_out, q_err = run_cmd([tc_path, "qdisc", "show", "dev", htb_target], 5.0)
    qdisc_htb_present = q_rc == 0 and ("qdisc htb 1:" in q_out)

    return {
        "route_present": route_present,
        "qdisc_htb_present": qdisc_htb_present,
        "route_rc": r_rc,
        "qdisc_rc": q_rc,
        "route_excerpt": (r_out.strip() or r_err.strip())[:256],
        "qdisc_excerpt": (q_out.strip() or q_err.strip())[:256],
    }


@dataclasses.dataclass
class ProbeConfig:
    stage2_active: bool = False
    soak_mode: bool = False
    duration_s: int = DEFAULT_DURATION_S
    soak_interval_s: float = DEFAULT_SOAK_INTERVAL_S
    cold_reboot_verified: bool = False
    proc_root: str = "/proc"
    wg_iface: str = DEFAULT_WG_IFACE
    wg_peer_iface: str = DEFAULT_WG_PEER_IFACE
    wg_local_cidr: str = DEFAULT_WG_LOCAL_CIDR
    wg_peer_cidr: str = DEFAULT_WG_PEER_CIDR
    wg_local_port: int = DEFAULT_WG_LOCAL_PORT
    wg_peer_port: int = DEFAULT_WG_PEER_PORT
    peer_endpoint: Optional[str] = None
    peer_public_key: Optional[str] = None
    htb_iface: Optional[str] = None
    allow_rndis_qdisc: bool = False
    control_url: Optional[str] = None
    bulk_url: Optional[str] = None
    benchmark_samples: int = 10
    tun_path: str = DEFAULT_TUN_PATH
    diag_path: str = EXPECTED_DIAG_PATH
    rndis_iface: str = EXPECTED_RNDIS_IFACE
    rndis_cidr: str = EXPECTED_RNDIS_CIDR
    deck_host: str = EXPECTED_DECK_HOST
    deck_port: int = EXPECTED_DECK_PORT
    lockfile: Optional[str] = None
    report_path: Optional[str] = None
    jsonl_path: Optional[str] = None
    key_dir: Optional[str] = None
    jsonl_max_total_bytes: int = DEFAULT_JSONL_CAP_BYTES
    install_signals: bool = True
    enable_watchdog: bool = True

    def resolved_paths(self, env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
        return {
            "runtime_dir": str(lab_runtime_dir(MODULE_NAME, env=env)),
            "lockfile": self.lockfile
            or str(lab_runtime_path(MODULE_NAME, "net_mesh_probe.lock", env=env)),
            "report_path": self.report_path
            or str(lab_runtime_path(MODULE_NAME, "net_mesh_probe_report.json", env=env)),
            "jsonl_path": self.jsonl_path
            or str(lab_runtime_path(MODULE_NAME, "net_mesh_probe.jsonl", env=env)),
            "key_dir": self.key_dir
            or str(lab_runtime_path(MODULE_NAME, "keys", env=env)),
        }


def resolve_control_url(config: ProbeConfig) -> str:
    """Resolve effective Stage 2B control-plane URL for the target interface.

    When ``config.control_url`` is omitted and HTB targets the WireGuard
    interface, default to the peer tunnel IP (e.g. ``10.99.77.2:8400``) so
    control traffic traverses ``wg-lab0`` rather than bypassing it via ``lo``.
    """
    if config.control_url:
        return config.control_url
    htb_target = config.htb_iface or config.wg_iface
    if htb_target == config.wg_iface:
        peer_ip = config.wg_peer_cidr.split("/", 1)[0].strip()
        return f"http://{peer_ip}:{config.deck_port}/api/meta"
    return f"http://{config.deck_host}:{config.deck_port}/api/meta"


def _runner_accepts_kwarg(fn: Callable[..., Any], kwarg: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == kwarg:
            return True
    return False


def _write_json_atomic(path: str, payload: Dict[str, Any]) -> None:
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{abs_path}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp_path, abs_path)


def _append_jsonl_safe(
    jsonl_path: str,
    record: Dict[str, Any],
    max_total_bytes: int = DEFAULT_JSONL_CAP_BYTES,
) -> Optional[int]:
    try:
        writer = RotatingJsonlWriter(jsonl_path, max_total_bytes=max_total_bytes)
        return writer.append(record)
    except OSError:
        return None


def run_probe(
    config: ProbeConfig,
    *,
    env: Optional[Mapping[str, str]] = None,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    run_cmd: CommandRunner = default_run_command,
    netlink_probe_fn: Callable[[], Dict[str, Any]] = probe_wireguard_netlink,
    deck_probe_fn: Callable[..., Dict[str, Any]] = snapshot_deck_server,
    htb_phase_runner: Callable[..., Dict[str, Any]] = measure_control_and_bulk_phase,
    wg_runner: Callable[..., Dict[str, Any]] = run_wireguard_stage2,
    htb_runner: Callable[..., Dict[str, Any]] = run_htb_stage2,
    soak_sample_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    soak_oom_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    clock_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Execute Stage 1 (always read-only) and optionally gated Stage 2."""
    paths = config.resolved_paths(env=env)
    env_opt_in = is_env_opt_in_enabled(env=env)
    htb_target = config.htb_iface or config.wg_iface

    base_report: Dict[str, Any] = {
        "module": MODULE_NAME,
        "timestamp_utc": _utc_iso(),
        "status": "STANDBY",
        "reason": "INIT",
        "env_opt_in": env_opt_in,
        "stage2_flag": config.stage2_active,
        "soak_mode": config.soak_mode,
        "duration_s": config.duration_s,
        "runtime_paths": paths,
        "unverified_hardware_assumptions": [dict(a) for a in UNVERIFIED_HARDWARE_ASSUMPTIONS],
        "graduation_criteria": dict(GRADUATION_CRITERIA),
        "stage1": None,
        "stage2": None,
        "non_interference": None,
        "teardown": None,
    }

    # Validate duration bounds upfront whenever Stage 2 or soak mode is requested.
    if config.stage2_active or config.soak_mode:
        dur_ok, dur_reason = validate_duration(
            config.duration_s,
            soak_mode=config.soak_mode,
        )
        if not dur_ok:
            base_report["status"] = "STANDBY"
            base_report["reason"] = dur_reason
            base_report["stage2"] = {
                "status": "STANDBY",
                "reason": dur_reason,
                "executed": False,
            }
            _append_jsonl_safe(
                paths["jsonl_path"],
                base_report,
                max_total_bytes=config.jsonl_max_total_bytes,
            )
            return base_report

    # Acquire LabInstanceLock before running probe stages.
    lock = LabInstanceLock(paths["lockfile"])
    lock_res = lock.try_acquire()
    if not lock_res.acquired:
        base_report["status"] = "STANDBY"
        base_report["reason"] = lock_res.reason
        base_report["lock"] = lock_res.to_dict()
        base_report["stage2"] = {
            "status": "STANDBY",
            "reason": lock_res.reason,
            "executed": False,
        }
        _append_jsonl_safe(
            paths["jsonl_path"],
            base_report,
            max_total_bytes=config.jsonl_max_total_bytes,
        )
        return base_report

    try:
        base_report["lock"] = lock_res.to_dict()

        # Stage 1: Always run strictly read-only capability probe.
        stage1 = run_stage1_capabilities(
            tun_path=config.tun_path,
            which_fn=which_fn,
            run_cmd=run_cmd,
            netlink_probe_fn=netlink_probe_fn,
        )
        base_report["stage1"] = stage1

        # Stage 2 dual opt-in gate check.
        if not config.stage2_active:
            base_report["stage2"] = {
                "status": "STANDBY",
                "reason": STANDBY_STAGE2_FLAG_REQUIRED,
                "executed": False,
            }
            base_report["status"] = stage1["status"]
            base_report["reason"] = (
                "OK"
                if stage1["status"] == "OK"
                else (stage1["standby_reasons"][0] if stage1["standby_reasons"] else "STANDBY")
            )
            _write_json_atomic(paths["report_path"], base_report)
            _append_jsonl_safe(
                paths["jsonl_path"],
                base_report,
                max_total_bytes=config.jsonl_max_total_bytes,
            )
            return base_report

        if not env_opt_in:
            base_report["stage2"] = {
                "status": "STANDBY",
                "reason": STANDBY_OPT_IN_REQUIRED,
                "executed": False,
            }
            base_report["status"] = "STANDBY"
            base_report["reason"] = STANDBY_OPT_IN_REQUIRED
            _write_json_atomic(paths["report_path"], base_report)
            _append_jsonl_safe(
                paths["jsonl_path"],
                base_report,
                max_total_bytes=config.jsonl_max_total_bytes,
            )
            return base_report

        # Pre-test non-interference snapshot before any active mutation.
        ip_path = stage1["binaries"]["tools"]["ip"]["path"]
        tc_path = stage1["binaries"]["tools"]["tc"]["path"]
        pre_ni = capture_non_interference_snapshot(
            rndis_iface=config.rndis_iface,
            rndis_cidr=config.rndis_cidr,
            deck_host=config.deck_host,
            deck_port=config.deck_port,
            diag_path=config.diag_path,
            ip_path=ip_path,
            run_cmd=run_cmd,
            deck_probe_fn=deck_probe_fn,
        )

        # Build pre-armed teardown plan so even crash/SIGKILL cleans up everything.
        loopback_mode = not (config.peer_endpoint and config.peer_public_key)
        planned_ifaces: List[str] = [config.wg_iface]
        planned_netns: List[str] = []
        planned_peer_netns: Optional[str] = None
        planned_files: List[str] = [os.path.join(paths["key_dir"], f"{config.wg_iface}.key")]
        if loopback_mode:
            planned_peer_netns = default_peer_netns_name()
            planned_netns.append(planned_peer_netns)
            planned_ifaces.append(config.wg_peer_iface)
            planned_files.append(os.path.join(paths["key_dir"], f"{config.wg_peer_iface}.key"))

        htb_allowed, _ = validate_htb_target_interface(
            htb_target,
            allow_rndis_qdisc=config.allow_rndis_qdisc,
        )
        teardown_plan = TeardownPlan(
            wg_interfaces=planned_ifaces,
            wg_netns=planned_netns,
            htb_interface=htb_target if htb_allowed else None,
            htb_restore_kind=None,
            ephemeral_files=planned_files,
            ip_path=ip_path or "ip",
            tc_path=tc_path or "tc",
        )
        teardown_mgr = TeardownManager(
            teardown_plan,
            duration_s=config.duration_s,
            runtime_dir=paths["runtime_dir"],
            run_cmd=run_cmd,
            install_signals=config.install_signals,
            enable_watchdog=config.enable_watchdog,
        )

        wg_result: Optional[Dict[str, Any]] = None
        htb_result: Optional[Dict[str, Any]] = None
        soak_report: Optional[Dict[str, Any]] = None
        watchdog_pid: Optional[int] = None

        try:
            watchdog_pid = teardown_mgr.arm()

            # Stage 2A: WireGuard verification.
            wg_result = wg_runner(
                wg_iface=config.wg_iface,
                peer_iface=config.wg_peer_iface,
                local_cidr=config.wg_local_cidr,
                peer_cidr=config.wg_peer_cidr,
                local_port=config.wg_local_port,
                peer_port=config.wg_peer_port,
                peer_endpoint=config.peer_endpoint,
                peer_public_key=config.peer_public_key,
                peer_netns=planned_peer_netns,
                key_dir=paths["key_dir"],
                handshake_timeout_s=min(8.0, float(config.duration_s)),
                which_fn=which_fn,
                run_cmd=run_cmd,
                registered_interfaces=teardown_plan.wg_interfaces,
                registered_netns=teardown_plan.wg_netns,
                registered_files=teardown_plan.ephemeral_files,
            )
            teardown_mgr.sync_plan()

            # Stage 2B: HTB QoS verification.
            effective_control_url = resolve_control_url(config)

            def _on_pre_qdisc(pre_qdisc: Dict[str, Any]) -> None:
                teardown_plan.htb_restore_kind = pre_qdisc.get("root_kind")
                teardown_mgr.sync_plan()

            htb_kwargs: Dict[str, Any] = {
                "target_iface": htb_target,
                "allow_rndis_qdisc": config.allow_rndis_qdisc,
                "control_url": effective_control_url,
                "bulk_url": config.bulk_url,
                "samples": config.benchmark_samples,
                "which_fn": which_fn,
                "run_cmd": run_cmd,
                "phase_runner": htb_phase_runner,
            }
            if _runner_accepts_kwarg(htb_runner, "on_pre_qdisc"):
                htb_kwargs["on_pre_qdisc"] = _on_pre_qdisc

            htb_result = htb_runner(**htb_kwargs)
            if isinstance(htb_result, dict) and isinstance(htb_result.get("pre_qdisc"), dict):
                root_kind = htb_result["pre_qdisc"].get("root_kind")
                if root_kind != teardown_plan.htb_restore_kind:
                    teardown_plan.htb_restore_kind = root_kind
                    teardown_mgr.sync_plan()

            # Stage 2C (optional soak mode): keep wg-lab0 and HTB qdisc active while
            # polling ip route and tc qdisc show for Android netd resets and sampling RSS/OOM.
            if config.soak_mode:
                netd_counters = {
                    "netd_route_resets": 0,
                    "netd_qdisc_resets": 0,
                    "netd_route_or_qdisc_resets": 0,
                }
                shaped_rtt = (
                    (htb_result.get("shaped") or {}).get("rtt_ms")
                    if isinstance(htb_result, dict)
                    else None
                )
                shaped_p95 = (
                    shaped_rtt.get("p95")
                    if isinstance(shaped_rtt, dict)
                    else None
                )

                def _soak_tick(_idx: int, _elapsed: float) -> Dict[str, Any]:
                    state = check_netd_state(
                        wg_iface=config.wg_iface,
                        htb_target=htb_target,
                        ip_path=ip_path or "ip",
                        tc_path=tc_path or "tc",
                        run_cmd=run_cmd,
                    )
                    if not state["route_present"]:
                        netd_counters["netd_route_resets"] += 1
                    if not state["qdisc_htb_present"]:
                        netd_counters["netd_qdisc_resets"] += 1
                    netd_counters["netd_route_or_qdisc_resets"] = (
                        netd_counters["netd_route_resets"]
                        + netd_counters["netd_qdisc_resets"]
                    )
                    return state

                effective_sample_fn = (
                    soak_sample_fn
                    if soak_sample_fn is not None
                    else lambda: sample_combined_rss(
                        proc_root=config.proc_root,
                        production_patterns=DEFAULT_PRODUCTION_PROC_PATTERNS,
                        lab_patterns=("net_mesh_probe",),
                    )
                )
                effective_oom_fn = (
                    soak_oom_fn
                    if soak_oom_fn is not None
                    else lambda: check_dmesg_oom(run_cmd=run_cmd)
                )
                soak_out_dir = os.path.dirname(os.path.abspath(paths["report_path"]))
                soak_report = run_soak(
                    out_dir=soak_out_dir,
                    duration_sec=float(config.duration_s),
                    interval_sec=float(config.soak_interval_s),
                    min_duration_sec=float(config.duration_s),
                    rss_budget_mb=RSS_BUDGET_MB,
                    proc_root=config.proc_root,
                    sample_fn=effective_sample_fn,
                    oom_fn=effective_oom_fn,
                    on_tick=_soak_tick,
                    clock_fn=clock_fn,
                    sleep_fn=sleep_fn,
                    write_files=False,
                )
                soak_report["module"] = MODULE_NAME
                soak_report["netd_route_resets"] = netd_counters["netd_route_resets"]
                soak_report["netd_qdisc_resets"] = netd_counters["netd_qdisc_resets"]
                soak_report["netd_route_or_qdisc_resets"] = netd_counters["netd_route_or_qdisc_resets"]
                soak_report["counters"] = dict(netd_counters)
                soak_report["shaped_control_p95_ms"] = shaped_p95
                soak_report["wg_verified"] = bool(wg_result and wg_result.get("status") == "VERIFIED")
                soak_report["htb_verified"] = bool(htb_result and htb_result.get("status") == "VERIFIED")
                soak_report["cold_reboot_verified"] = bool(config.cold_reboot_verified)

                extra_failures = list(soak_report.get("failure_reasons") or [])
                if netd_counters["netd_route_or_qdisc_resets"] > int(
                    GRADUATION_CRITERIA["max_netd_route_or_qdisc_resets"]  # type: ignore[arg-type]
                ):
                    extra_failures.append(
                        f"netd_route_or_qdisc_resets={netd_counters['netd_route_or_qdisc_resets']} > 0"
                    )
                max_p95 = float(
                    GRADUATION_CRITERIA["max_control_api_p95_ms_under_bulk_load"]  # type: ignore[arg-type]
                )
                if shaped_p95 is not None and float(shaped_p95) >= max_p95:
                    extra_failures.append(
                        f"shaped_control_p95_ms={shaped_p95} >= {max_p95}"
                    )
                soak_report["failure_reasons"] = extra_failures
                soak_report["status"] = "PASS" if not extra_failures else "FAIL"

                ts_slug = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
                soak_file = os.path.join(soak_out_dir, f"soak_{ts_slug}.json")
                latest_file = os.path.join(soak_out_dir, "latest_soak.json")
                _write_json_atomic(soak_file, soak_report)
                _write_json_atomic(latest_file, soak_report)
                soak_report["soak_file"] = soak_file
                soak_report["latest_file"] = latest_file
        finally:
            teardown_res = teardown_mgr.teardown()

        # Post-test non-interference snapshot.
        post_ni = capture_non_interference_snapshot(
            rndis_iface=config.rndis_iface,
            rndis_cidr=config.rndis_cidr,
            deck_host=config.deck_host,
            deck_port=config.deck_port,
            diag_path=config.diag_path,
            ip_path=ip_path,
            run_cmd=run_cmd,
            deck_probe_fn=deck_probe_fn,
        )
        ni_report = compare_non_interference(pre_ni, post_ni)

        wg_ok = bool(wg_result and wg_result.get("status") == "VERIFIED")
        htb_ok = bool(htb_result and htb_result.get("status") == "VERIFIED")
        teardown_clean = bool(
            teardown_res.get("verification", {}).get("clean", False)
        )
        ni_ok = not ni_report["interference_detected"]

        if wg_ok and htb_ok and teardown_clean and ni_ok:
            s2_status = "VERIFIED"
            s2_reason = "OK"
        else:
            s2_status = "STANDBY"
            if not ni_ok:
                s2_reason = "INTERFERENCE_DETECTED"
            elif not teardown_clean:
                s2_reason = "TEARDOWN_INCOMPLETE"
            elif wg_result and wg_result.get("status") != "VERIFIED":
                s2_reason = str(wg_result.get("reason") or "STANDBY")
            elif htb_result and htb_result.get("status") != "VERIFIED":
                s2_reason = str(htb_result.get("reason") or "STANDBY")
            else:
                s2_reason = "STANDBY"

        base_report["stage2"] = {
            "status": s2_status,
            "reason": s2_reason,
            "executed": True,
            "watchdog_pid": watchdog_pid,
            "wireguard": wg_result,
            "htb_qos": htb_result,
            "soak": soak_report,
        }
        base_report["non_interference"] = ni_report
        base_report["teardown"] = teardown_res
        base_report["status"] = s2_status
        base_report["reason"] = s2_reason

        _write_json_atomic(paths["report_path"], base_report)
        _append_jsonl_safe(
            paths["jsonl_path"],
            base_report,
            max_total_bytes=config.jsonl_max_total_bytes,
        )
        return base_report
    finally:
        lock.release()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="net_mesh_probe",
        description=(
            "Two-stage isolated WireGuard, /dev/net/tun, Linux bridge, and tc HTB "
            "capability & QoS lab probe for TB-X704V."
        ),
    )
    parser.add_argument(
        "--stage2-active",
        action="store_true",
        help=(
            f"Enable Stage 2 active WireGuard & HTB testing (also requires "
            f"{ENV_OPT_IN}=1 in the environment)."
        ),
    )
    parser.add_argument(
        "--soak",
        action="store_true",
        help=(
            f"Enable explicit Stage 2 soak mode (allows duration up to {MAX_SOAK_DURATION_S}s, "
            "polls ip route and tc qdisc for Android netd resets, samples RSS/OOM, and writes latest_soak.json)."
        ),
    )
    parser.add_argument(
        "--soak-interval",
        type=float,
        default=DEFAULT_SOAK_INTERVAL_S,
        help=f"Seconds between soak RSS/netd polls (default: {DEFAULT_SOAK_INTERVAL_S}).",
    )
    parser.add_argument(
        "--cold-reboot-verified",
        action="store_true",
        help="Operator attestation that cold-reboot clean recovery passed on TB-X704V.",
    )
    parser.add_argument(
        "--duration",
        type=int,
        default=None,
        help=(
            f"Mandatory bounded deadman teardown duration in seconds "
            f"(default: {DEFAULT_DURATION_S}, max: {MAX_DURATION_S}; "
            f"with --soak: default/max {MAX_SOAK_DURATION_S})."
        ),
    )
    parser.add_argument(
        "--wg-iface",
        default=DEFAULT_WG_IFACE,
        help=f"Ephemeral WireGuard interface name (default: {DEFAULT_WG_IFACE}).",
    )
    parser.add_argument(
        "--wg-local-cidr",
        default=DEFAULT_WG_LOCAL_CIDR,
        help=f"Dedicated non-conflicting local WireGuard CIDR (default: {DEFAULT_WG_LOCAL_CIDR}).",
    )
    parser.add_argument(
        "--wg-peer-cidr",
        default=DEFAULT_WG_PEER_CIDR,
        help=f"Dedicated peer WireGuard CIDR (default: {DEFAULT_WG_PEER_CIDR}).",
    )
    parser.add_argument(
        "--peer-endpoint",
        default=None,
        help="Optional LAN/Scout peer WireGuard endpoint (host:port). Defaults to local loopback peer.",
    )
    parser.add_argument(
        "--peer-public-key",
        default=None,
        help="Optional LAN/Scout peer WireGuard public key (paired with --peer-endpoint).",
    )
    parser.add_argument(
        "--htb-iface",
        default=None,
        help=(
            "Target interface for temporary HTB qdisc attachment (default: --wg-iface). "
            "wlan*/rmnet* are always forbidden; rndis0 requires --allow-rndis-qdisc."
        ),
    )
    parser.add_argument(
        "--allow-rndis-qdisc",
        action="store_true",
        help="Explicitly permit temporary HTB attachment on rndis0 (disabled by default).",
    )
    parser.add_argument(
        "--control-url",
        default=None,
        help=(
            "Control-plane URL for RTT benchmarking. Defaults to the peer tunnel IP "
            "(http://<wg-peer-ip>:8400/api/meta) when targeting --wg-iface so traffic "
            "traverses the target interface instead of lo."
        ),
    )
    parser.add_argument(
        "--bulk-url",
        default=None,
        help=(
            "Optional bulk download URL routed over the target interface "
            "(e.g. http://10.99.77.2:8401/bulk; use a separate port from :8400 so "
            "bulk replies stay in class 1:20)."
        ),
    )
    parser.add_argument(
        "--samples",
        type=int,
        default=10,
        help="Number of control-plane HTTP RTT samples per benchmark phase (default: 10).",
    )
    parser.add_argument("--lockfile", default=None, help=f"Override lockfile (default: {DEFAULT_LOCKFILE}).")
    parser.add_argument("--report", default=None, help=f"Override JSON report path (default: {DEFAULT_REPORT_PATH}).")
    parser.add_argument("--jsonl", default=None, help=f"Override JSONL log path (default: {DEFAULT_JSONL_PATH}).")
    parser.add_argument("--key-dir", default=None, help=f"Override ephemeral key dir (default: {DEFAULT_KEY_DIR}).")
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print full structured JSON report to stdout.",
    )
    return parser


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    effective_duration = (
        int(args.duration)
        if args.duration is not None
        else (DEFAULT_SOAK_DURATION_S if args.soak else DEFAULT_DURATION_S)
    )
    cfg = ProbeConfig(
        stage2_active=bool(args.stage2_active),
        soak_mode=bool(args.soak),
        duration_s=effective_duration,
        soak_interval_s=float(args.soak_interval),
        cold_reboot_verified=bool(args.cold_reboot_verified),
        wg_iface=str(args.wg_iface),
        wg_local_cidr=str(args.wg_local_cidr),
        wg_peer_cidr=str(args.wg_peer_cidr),
        peer_endpoint=args.peer_endpoint,
        peer_public_key=args.peer_public_key,
        htb_iface=args.htb_iface,
        allow_rndis_qdisc=bool(args.allow_rndis_qdisc),
        control_url=args.control_url,
        bulk_url=args.bulk_url,
        benchmark_samples=max(1, int(args.samples)),
        lockfile=args.lockfile,
        report_path=args.report,
        jsonl_path=args.jsonl,
        key_dir=args.key_dir,
    )

    report = run_probe(cfg, env=env)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(
            f"[net_mesh_probe] status={report['status']} reason={report['reason']} "
            f"stage2_executed={bool((report.get('stage2') or {}).get('executed'))}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
