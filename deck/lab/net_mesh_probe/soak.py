#!/usr/bin/env python3
"""30-minute (1800s) WireGuard + HTB QoS soak runner for net_mesh_probe.

Maintains dual opt-in (``DECK_LAB_NET_MESH_PROBE=1`` and ``--stage2-active``),
``LabInstanceLock``, and ``TeardownManager`` (deadman watchdog armed up to
1800s) while keeping ``MAX_DURATION_S = 300`` for standard probes.

During the soak window, each tick:
- Polls ``ip route`` and ``tc qdisc show`` for Android ``netd`` resets.
- Measures shaped control-plane RTT under bulk load, enforcing p95 < 100.0 ms.
- Samples combined production + lab RSS via ``measure_pipeline_rss_mb`` and
  tracks production daemon PID stability.
- Checks ``dmesg`` for OOM events pre- and post-soak.
- Writes ``soak_<ts>.json`` and ``latest_soak.json`` atomically.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

if __package__ in (None, ""):  # pragma: no cover - direct script execution inside chroot
    _repo_root = Path(__file__).resolve().parent.parent.parent.parent
    if str(_repo_root) not in sys.path:
        sys.path.insert(0, str(_repo_root))

from deck.lab.gates import DEFAULT_PRODUCTION_RESTART_PROCESSES
from deck.lab.net_mesh_probe import (
    DEFAULT_RUNTIME_DIR,
    DEFAULT_SOAK_REPORT_PATH,
    DEFAULT_WG_IFACE,
    DEFAULT_WG_LOCAL_CIDR,
    DEFAULT_WG_LOCAL_PORT,
    DEFAULT_WG_PEER_CIDR,
    DEFAULT_WG_PEER_IFACE,
    DEFAULT_WG_PEER_PORT,
    ENV_OPT_IN,
    GRADUATION_CRITERIA,
    LabInstanceLock,
    MAX_SOAK_DURATION_S,
    MODULE_NAME,
    RSS_BUDGET_MB,
    SOAK_DURATION_S,
    STANDBY_OPT_IN_REQUIRED,
    STANDBY_STAGE2_FLAG_REQUIRED,
    lab_runtime_dir,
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
from deck.lab.net_mesh_probe.peer_server import start_peer_http_server
from deck.lab.net_mesh_probe.probe import (
    ProbeConfig,
    is_env_opt_in_enabled,
    resolve_bulk_url,
    resolve_control_url,
    validate_duration,
)
from deck.lab.net_mesh_probe.teardown import TeardownManager, TeardownPlan
from deck.lab.net_mesh_probe.wireguard import (
    default_peer_netns_name,
    run_wireguard_stage2,
    validate_remote_peer_config,
)
from deck.lab.runtime import (
    measure_pipeline_rss_mb,
    utc_iso,
    write_json_atomic,
)

DEFAULT_SAMPLE_INTERVAL_SEC = 60.0
_OOM_RE = re.compile(r"(out of memory|oom-killer|killed process)", re.IGNORECASE)
_MAX_REPORTED_OOM_EVENTS = 20
_MAX_RESET_EVENTS = 25

_PRODUCTION_PATTERNS: Tuple[str, ...] = (
    "deck_server",
    "rf_collector",
    "rf_watchdog",
    "lte_watch",
    "lte_decode",
    "qcsuper",
    "usb_pull",
    "talk_ptt",
    "rndis_keep",
)
_LAB_PATTERNS: Tuple[str, ...] = (
    "net_mesh_probe/soak.py",
    "net_mesh_probe/probe.py",
    "net_mesh_probe/peer_server.py",
    "net_mesh_probe.soak",
    "net_mesh_probe.probe",
)


def _check_dmesg_oom() -> Dict[str, Any]:
    try:
        proc = subprocess.run(
            ["dmesg"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode != 0:
            return {"accessible": False, "oom_events": [], "oom_count": 0}
        hits = [line.strip() for line in proc.stdout.splitlines() if _OOM_RE.search(line)]
        return {"accessible": True, "oom_events": hits, "oom_count": len(hits)}
    except (OSError, subprocess.SubprocessError):
        return {"accessible": False, "oom_events": [], "oom_count": 0}


def _compute_new_oom(
    oom_pre: Mapping[str, Any],
    oom_post: Mapping[str, Any],
) -> Tuple[bool, int, List[str]]:
    accessible = bool(oom_pre.get("accessible")) and bool(oom_post.get("accessible"))
    if not accessible:
        return False, 0, []
    pre_events = list(oom_pre.get("oom_events") or [])
    post_events = list(oom_post.get("oom_events") or [])
    pre_count = (
        int(oom_pre["oom_count"]) if oom_pre.get("oom_count") is not None else len(pre_events)
    )
    post_count = (
        int(oom_post["oom_count"]) if oom_post.get("oom_count") is not None else len(post_events)
    )
    remaining = Counter(pre_events)
    new_all: List[str] = []
    for ev in post_events:
        if remaining[ev] > 0:
            remaining[ev] -= 1
        else:
            new_all.append(ev)
    new_count = max(len(new_all), max(0, post_count - pre_count))
    return True, new_count, new_all[-_MAX_REPORTED_OOM_EVENTS:]


def _scan_tracked_pids(
    proc_root: str = "/proc",
    tracked_processes: Sequence[str] = DEFAULT_PRODUCTION_RESTART_PROCESSES,
) -> Dict[str, Set[int]]:
    result: Dict[str, Set[int]] = {proc: set() for proc in tracked_processes}
    root = Path(proc_root)
    if not root.is_dir():
        return result
    try:
        entries = os.listdir(root)
    except OSError:
        return result
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            raw_cmd = (root / entry / "cmdline").read_bytes()
        except OSError:
            continue
        cmdline = " ".join(
            tok.decode("utf-8", "replace") for tok in raw_cmd.split(b"\0") if tok
        )
        if not cmdline:
            continue
        for proc in tracked_processes:
            if proc in cmdline:
                result[proc].add(pid)
    return result


def sample_net_mesh_rss(
    proc_root: str = "/proc",
    tracked_processes: Sequence[str] = DEFAULT_PRODUCTION_RESTART_PROCESSES,
) -> Dict[str, Any]:
    total_mb, per_proc = measure_pipeline_rss_mb(
        proc_root=proc_root,
        patterns=_PRODUCTION_PATTERNS + _LAB_PATTERNS,
    )
    tracked_pids = _scan_tracked_pids(
        proc_root=proc_root,
        tracked_processes=tracked_processes,
    )
    return {
        "ts": utc_iso(),
        "total_rss_mb": total_mb,
        "process_count": len(per_proc),
        "tracked_pids": {p: sorted(pids) for p, pids in tracked_pids.items()},
    }


def _normalize_lines(text: str) -> Tuple[str, ...]:
    return tuple(sorted(line.strip() for line in text.splitlines() if line.strip()))


def poll_netd_state(
    *,
    wg_iface: str,
    htb_target: str,
    ip_path: str = "ip",
    tc_path: str = "tc",
    run_cmd: CommandRunner = default_run_command,
) -> Dict[str, Any]:
    """Poll ``ip route show`` and ``tc qdisc show`` for Android ``netd`` resets."""
    r_rc, r_out, r_err = run_cmd([ip_path, "route", "show", "dev", wg_iface], 5.0)
    q_rc, q_out, q_err = run_cmd([tc_path, "qdisc", "show", "dev", htb_target], 5.0)
    route_lines = _normalize_lines(r_out) if r_rc == 0 else ()
    qdisc_lines = _normalize_lines(q_out) if q_rc == 0 else ()
    has_htb_root = any("htb" in ln and "1:" in ln for ln in qdisc_lines)
    return {
        "route_rc": r_rc,
        "route_lines": route_lines,
        "route_err": r_err.strip()[:200],
        "qdisc_rc": q_rc,
        "qdisc_lines": qdisc_lines,
        "qdisc_err": q_err.strip()[:200],
        "has_htb_root": has_htb_root,
    }


def run_soak(
    config: Optional[ProbeConfig] = None,
    *,
    duration_s: int = SOAK_DURATION_S,
    interval_sec: float = DEFAULT_SAMPLE_INTERVAL_SEC,
    out_dir: Optional[Path] = None,
    rss_budget_mb: float = RSS_BUDGET_MB,
    proc_root: str = "/proc",
    cold_reboot_verified: bool = False,
    env: Optional[Mapping[str, str]] = None,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    run_cmd: CommandRunner = default_run_command,
    netlink_probe_fn: Callable[[], Dict[str, Any]] = probe_wireguard_netlink,
    deck_probe_fn: Callable[..., Dict[str, Any]] = snapshot_deck_server,
    htb_phase_runner: Callable[..., Dict[str, Any]] = measure_control_and_bulk_phase,
    wg_runner: Callable[..., Dict[str, Any]] = run_wireguard_stage2,
    htb_runner: Callable[..., Dict[str, Any]] = run_htb_stage2,
    peer_server_starter: Callable[..., Dict[str, Any]] = start_peer_http_server,
    rss_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    oom_fn: Callable[[], Dict[str, Any]] = _check_dmesg_oom,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    tracked_processes: Sequence[str] = DEFAULT_PRODUCTION_RESTART_PROCESSES,
) -> Dict[str, Any]:
    """Execute a 30-minute net_mesh_probe soak and write ``latest_soak.json``."""
    cfg = config or ProbeConfig(stage2_active=True, duration_s=duration_s)
    effective_duration = int(duration_s if config is None else cfg.duration_s)
    if interval_sec < 0:
        raise ValueError(f"interval_sec must be >= 0, got {interval_sec}")
    if rss_budget_mb <= 0:
        raise ValueError(f"rss_budget_mb must be > 0, got {rss_budget_mb}")

    max_p95_budget_ms = float(
        GRADUATION_CRITERIA["max_control_api_p95_ms_under_bulk_load"]
    )
    out_path = Path(out_dir) if out_dir is not None else lab_runtime_dir(MODULE_NAME, env=env)
    paths = cfg.resolved_paths(env=env)
    env_opt_in = is_env_opt_in_enabled(env=env)

    def _standby_report(reason: str) -> Dict[str, Any]:
        return {
            "schema_version": 1,
            "module": MODULE_NAME,
            "ts_start": utc_iso(),
            "ts_end": utc_iso(),
            "status": "STANDBY",
            "reason": reason,
            "rss_budget_mb": rss_budget_mb,
            "peak_total_rss_mb": 0.0,
            "duration_nominal_sec": float(effective_duration),
            "elapsed_sec": 0.0,
            "dmesg_accessible": False,
            "new_oom_count": 0,
            "new_oom_events": [],
            "production_restarts": {p: 0 for p in tracked_processes},
            "netd_route_resets": 0,
            "netd_qdisc_resets": 0,
            "netd_total_resets": 0,
            "netd_reset_events": [],
            "max_shaped_control_p95_ms": None,
            "max_control_p95_budget_ms": max_p95_budget_ms,
            "teardown_clean": False,
            "interference_detected": False,
            "cold_reboot_verified": bool(cold_reboot_verified),
        }

    # Validate duration up to MAX_SOAK_DURATION_S (1800s).
    dur_ok, dur_reason = validate_duration(
        effective_duration,
        max_duration_s=MAX_SOAK_DURATION_S,
    )
    if not dur_ok:
        return _standby_report(dur_reason)

    if not cfg.stage2_active:
        return _standby_report(STANDBY_STAGE2_FLAG_REQUIRED)
    if not env_opt_in:
        return _standby_report(STANDBY_OPT_IN_REQUIRED)

    peer_ok, peer_reason, _ = validate_remote_peer_config(
        cfg.peer_endpoint,
        cfg.peer_public_key,
        cfg.wg_private_key_file,
    )
    if not peer_ok:
        return _standby_report(peer_reason)

    lock = LabInstanceLock(paths["lockfile"])
    lock_res = lock.try_acquire()
    if not lock_res.acquired:
        return _standby_report(lock_res.reason)

    effective_rss_fn = rss_fn or (
        lambda: sample_net_mesh_rss(
            proc_root=proc_root,
            tracked_processes=tracked_processes,
        )
    )

    try:
        ts_start = utc_iso()
        ts_slug = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        t0 = clock_fn()
        oom_pre = oom_fn()

        stage1 = run_stage1_capabilities(
            tun_path=cfg.tun_path,
            which_fn=which_fn,
            run_cmd=run_cmd,
            netlink_probe_fn=netlink_probe_fn,
        )
        ip_path = stage1["binaries"]["tools"]["ip"]["path"] or "ip"
        tc_path = stage1["binaries"]["tools"]["tc"]["path"] or "tc"
        htb_target = cfg.htb_iface or cfg.wg_iface

        pre_ni = capture_non_interference_snapshot(
            rndis_iface=cfg.rndis_iface,
            rndis_cidr=cfg.rndis_cidr,
            deck_host=cfg.deck_host,
            deck_port=cfg.deck_port,
            diag_path=cfg.diag_path,
            ip_path=ip_path,
            run_cmd=run_cmd,
            deck_probe_fn=deck_probe_fn,
        )

        loopback_mode = not (
            cfg.peer_endpoint and cfg.peer_public_key and cfg.wg_private_key_file
        )
        planned_ifaces: List[str] = [cfg.wg_iface]
        planned_netns: List[str] = []
        planned_peer_netns: Optional[str] = None
        planned_files: List[str] = []
        if not cfg.wg_private_key_file:
            planned_files.append(os.path.join(paths["key_dir"], f"{cfg.wg_iface}.key"))
        if loopback_mode:
            planned_peer_netns = default_peer_netns_name()
            planned_netns.append(planned_peer_netns)
            planned_ifaces.append(cfg.wg_peer_iface)
            planned_files.append(os.path.join(paths["key_dir"], f"{cfg.wg_peer_iface}.key"))

        htb_allowed, _ = validate_htb_target_interface(
            htb_target,
            allow_rndis_qdisc=cfg.allow_rndis_qdisc,
        )
        teardown_plan = TeardownPlan(
            wg_interfaces=planned_ifaces,
            wg_netns=planned_netns,
            htb_interface=None,
            htb_restore_kind=None,
            ephemeral_files=planned_files,
            ip_path=ip_path,
            tc_path=tc_path,
        )
        teardown_mgr = TeardownManager(
            teardown_plan,
            duration_s=effective_duration,
            runtime_dir=paths["runtime_dir"],
            run_cmd=run_cmd,
            install_signals=cfg.install_signals,
            enable_watchdog=cfg.enable_watchdog,
        )

        wg_result: Optional[Dict[str, Any]] = None
        htb_result: Optional[Dict[str, Any]] = None
        samples: List[Dict[str, Any]] = []
        peak_total_mb = 0.0
        netd_route_resets = 0
        netd_qdisc_resets = 0
        netd_reset_events: List[Dict[str, Any]] = []
        max_shaped_p95_ms: Optional[float] = None
        prev_pids: Dict[str, Set[int]] = {p: set() for p in tracked_processes}
        ever_seen: Dict[str, bool] = {p: False for p in tracked_processes}
        production_restarts: Dict[str, int] = {p: 0 for p in tracked_processes}

        def _record_rss_and_pids() -> Dict[str, Any]:
            nonlocal peak_total_mb
            s = effective_rss_fn()
            total_mb = float(s.get("total_rss_mb", 0.0))
            peak_total_mb = max(peak_total_mb, total_mb)
            raw_tp = s.get("tracked_pids") if isinstance(s.get("tracked_pids"), Mapping) else {}
            for proc in tracked_processes:
                cur: Set[int] = set()
                val = raw_tp.get(proc)
                if isinstance(val, int) and not isinstance(val, bool):
                    cur.add(val)
                elif isinstance(val, (list, tuple, set)):
                    for item in val:
                        if isinstance(item, int) and not isinstance(item, bool):
                            cur.add(item)
                if not ever_seen[proc]:
                    if cur:
                        ever_seen[proc] = True
                    prev_pids[proc] = cur
                else:
                    added = cur - prev_pids[proc]
                    removed = prev_pids[proc] - cur
                    if added and removed:
                        production_restarts[proc] += min(len(added), len(removed))
                    prev_pids[proc] = cur
            return s

        try:
            teardown_mgr.arm()

            wg_result = wg_runner(
                wg_iface=cfg.wg_iface,
                peer_iface=cfg.wg_peer_iface,
                local_cidr=cfg.wg_local_cidr,
                peer_cidr=cfg.wg_peer_cidr,
                local_port=cfg.wg_local_port,
                peer_port=cfg.wg_peer_port,
                peer_endpoint=cfg.peer_endpoint,
                peer_public_key=cfg.peer_public_key,
                peer_netns=planned_peer_netns,
                key_dir=paths["key_dir"],
                handshake_timeout_s=min(8.0, float(effective_duration)),
                which_fn=which_fn,
                run_cmd=run_cmd,
                registered_interfaces=teardown_plan.wg_interfaces,
                registered_netns=teardown_plan.wg_netns,
                registered_files=teardown_plan.ephemeral_files,
            )
            teardown_mgr.sync_plan()
            wg_verified = isinstance(wg_result, dict) and wg_result.get("status") == "VERIFIED"

            if loopback_mode and wg_verified and wg_result.get("peer_netns"):
                peer_ip = cfg.wg_peer_cidr.split("/", 1)[0].strip()
                peer_server_starter(
                    ip_path=ip_path,
                    peer_netns=str(wg_result["peer_netns"]),
                    bind_host=peer_ip,
                    port=cfg.deck_port,
                    runtime_dir=paths["runtime_dir"],
                    registered_pids=teardown_plan.ephemeral_pids,
                    registered_files=teardown_plan.ephemeral_files,
                )
                teardown_mgr.sync_plan()

            if wg_verified:
                if htb_allowed:
                    teardown_plan.htb_interface = htb_target
                    teardown_mgr.sync_plan()

                effective_control_url = resolve_control_url(cfg)
                effective_bulk_url = resolve_bulk_url(cfg)

                def _on_pre_qdisc(pre_qdisc: Dict[str, Any]) -> None:
                    teardown_plan.htb_restore_kind = pre_qdisc.get("root_kind")
                    teardown_mgr.sync_plan()

                htb_result = htb_runner(
                    target_iface=htb_target,
                    allow_rndis_qdisc=cfg.allow_rndis_qdisc,
                    control_url=effective_control_url,
                    bulk_url=effective_bulk_url,
                    samples=cfg.benchmark_samples,
                    max_control_p95_ms=max_p95_budget_ms,
                    which_fn=which_fn,
                    run_cmd=run_cmd,
                    phase_runner=htb_phase_runner,
                    on_pre_qdisc=_on_pre_qdisc,
                )
                shaped_init = (htb_result or {}).get("shaped") if isinstance(htb_result, dict) else None
                if isinstance(shaped_init, dict):
                    init_p95 = (shaped_init.get("rtt_ms") or {}).get("p95")
                    if isinstance(init_p95, (int, float)) and not isinstance(init_p95, bool) and math.isfinite(float(init_p95)):
                        max_shaped_p95_ms = float(init_p95)

                # Capture post-setup route and qdisc baseline for Android netd reset detection.
                baseline_netd = poll_netd_state(
                    wg_iface=cfg.wg_iface,
                    htb_target=htb_target,
                    ip_path=ip_path,
                    tc_path=tc_path,
                    run_cmd=run_cmd,
                )
                num_ticks = max(
                    1,
                    int(effective_duration // interval_sec) + 1 if interval_sec > 0 else 1,
                )
                for tick in range(num_ticks):
                    rss_snap = _record_rss_and_pids()
                    cur_netd = poll_netd_state(
                        wg_iface=cfg.wg_iface,
                        htb_target=htb_target,
                        ip_path=ip_path,
                        tc_path=tc_path,
                        run_cmd=run_cmd,
                    )
                    route_reset = (
                        cur_netd["route_rc"] != 0
                        or (baseline_netd["route_lines"] and cur_netd["route_lines"] != baseline_netd["route_lines"])
                    )
                    qdisc_reset = (
                        cur_netd["qdisc_rc"] != 0
                        or (baseline_netd["has_htb_root"] and not cur_netd["has_htb_root"])
                        or (baseline_netd["qdisc_lines"] and cur_netd["qdisc_lines"] != baseline_netd["qdisc_lines"])
                    )
                    if route_reset:
                        netd_route_resets += 1
                        if len(netd_reset_events) < _MAX_RESET_EVENTS:
                            netd_reset_events.append(
                                {
                                    "tick": tick,
                                    "ts": utc_iso(),
                                    "kind": "route_reset",
                                    "route_rc": cur_netd["route_rc"],
                                    "route_lines": list(cur_netd["route_lines"]),
                                }
                            )
                    if qdisc_reset:
                        netd_qdisc_resets += 1
                        if len(netd_reset_events) < _MAX_RESET_EVENTS:
                            netd_reset_events.append(
                                {
                                    "tick": tick,
                                    "ts": utc_iso(),
                                    "kind": "qdisc_reset",
                                    "qdisc_rc": cur_netd["qdisc_rc"],
                                    "qdisc_lines": list(cur_netd["qdisc_lines"]),
                                }
                            )

                    phase = htb_phase_runner(
                        control_url=effective_control_url,
                        bulk_url=effective_bulk_url,
                        samples=cfg.benchmark_samples,
                    )
                    tick_p95: Optional[float] = None
                    if isinstance(phase, dict):
                        raw_p95 = (phase.get("rtt_ms") or {}).get("p95")
                        if (
                            isinstance(raw_p95, (int, float))
                            and not isinstance(raw_p95, bool)
                            and math.isfinite(float(raw_p95))
                        ):
                            tick_p95 = float(raw_p95)
                            max_shaped_p95_ms = (
                                tick_p95
                                if max_shaped_p95_ms is None
                                else max(max_shaped_p95_ms, tick_p95)
                            )

                    samples.append(
                        {
                            "tick": tick,
                            "ts": rss_snap.get("ts", utc_iso()),
                            "total_rss_mb": rss_snap.get("total_rss_mb", 0.0),
                            "shaped_p95_ms": tick_p95,
                            "route_reset": route_reset,
                            "qdisc_reset": qdisc_reset,
                        }
                    )
                    if tick + 1 < num_ticks and interval_sec > 0:
                        sleep_fn(interval_sec)
        finally:
            teardown_res = teardown_mgr.teardown()

        post_ni = capture_non_interference_snapshot(
            rndis_iface=cfg.rndis_iface,
            rndis_cidr=cfg.rndis_cidr,
            deck_host=cfg.deck_host,
            deck_port=cfg.deck_port,
            diag_path=cfg.diag_path,
            ip_path=ip_path,
            run_cmd=run_cmd,
            deck_probe_fn=deck_probe_fn,
        )
        ni_report = compare_non_interference(pre_ni, post_ni)
        oom_post = oom_fn()
        dmesg_accessible, new_oom_count, new_oom = _compute_new_oom(oom_pre, oom_post)
        elapsed_sec = round(max(0.0, clock_fn() - t0), 2)
        duration_nominal_sec = round(
            max(0, len(samples) - 1) * interval_sec if len(samples) > 1 else float(effective_duration),
            2,
        )

        wg_ok = bool(wg_result and wg_result.get("status") == "VERIFIED")
        htb_ok = bool(htb_result and htb_result.get("status") == "VERIFIED")
        teardown_clean = bool(
            teardown_res.get("verification", {}).get("clean", False)
        )
        interference_detected = bool(ni_report.get("interference_detected"))
        netd_total_resets = netd_route_resets + netd_qdisc_resets
        total_restarts = sum(production_restarts.values())
        restarted_processes = [p for p, c in production_restarts.items() if c > 0]

        fail_reasons: List[str] = []
        inconclusive_reasons: List[str] = []

        if not wg_ok:
            inconclusive_reasons.append(
                f"WireGuard stage2 not verified ({(wg_result or {}).get('reason', 'STANDBY')})"
            )
        if wg_ok and not htb_ok:
            fail_reasons.append(
                f"HTB QoS stage2 failed ({(htb_result or {}).get('reason', 'FAIL')})"
            )
        if netd_total_resets > int(GRADUATION_CRITERIA["max_netd_route_or_qdisc_resets"]):
            fail_reasons.append(
                f"Android netd reset(s) detected: route_resets={netd_route_resets}, "
                f"qdisc_resets={netd_qdisc_resets}"
            )
        if max_shaped_p95_ms is not None and max_shaped_p95_ms >= max_p95_budget_ms:
            fail_reasons.append(
                f"shaped control p95 {max_shaped_p95_ms} ms >= {max_p95_budget_ms} ms budget"
            )
        elif wg_ok and max_shaped_p95_ms is None:
            fail_reasons.append("shaped control p95 latency was not measured")
        if peak_total_mb >= rss_budget_mb:
            fail_reasons.append(
                f"peak total RSS {round(peak_total_mb, 2)} MB >= {rss_budget_mb} MB budget"
            )
        if new_oom_count > 0:
            fail_reasons.append(f"{new_oom_count} new OOM event(s) detected")
        if total_restarts > 0:
            fail_reasons.append(
                f"{total_restarts} production daemon restart(s) detected ({', '.join(restarted_processes)})"
            )
        if not teardown_clean:
            fail_reasons.append("teardown verification was not clean")
        if interference_detected:
            fail_reasons.append("production non-interference violation detected")
        if not dmesg_accessible:
            inconclusive_reasons.append("dmesg not accessible; cannot verify zero OOM events")

        if fail_reasons:
            status = "FAIL"
            reason = "; ".join(fail_reasons + inconclusive_reasons)
        elif inconclusive_reasons:
            status = "STANDBY" if not wg_ok else "INCONCLUSIVE"
            reason = "; ".join(inconclusive_reasons)
        else:
            status = "PASS"
            reason = (
                f"net_mesh soak passed ({duration_nominal_sec}s, peak RSS {round(peak_total_mb, 2)} MB "
                f"< {rss_budget_mb} MB, max p95 {max_shaped_p95_ms} ms < {max_p95_budget_ms} ms, "
                "0 netd resets, 0 OOM)"
            )

        report: Dict[str, Any] = {
            "schema_version": 1,
            "module": MODULE_NAME,
            "ts_start": ts_start,
            "ts_end": utc_iso(),
            "status": status,
            "reason": reason,
            "rss_budget_mb": rss_budget_mb,
            "peak_total_rss_mb": round(peak_total_mb, 2),
            "samples_count": len(samples),
            "interval_sec": interval_sec,
            "duration_nominal_sec": duration_nominal_sec,
            "elapsed_sec": elapsed_sec,
            "dmesg_accessible": dmesg_accessible,
            "new_oom_count": new_oom_count,
            "new_oom_events": new_oom,
            "production_restarts": production_restarts,
            "restarted_processes": restarted_processes,
            "netd_route_resets": netd_route_resets,
            "netd_qdisc_resets": netd_qdisc_resets,
            "netd_total_resets": netd_total_resets,
            "netd_reset_events": netd_reset_events,
            "max_shaped_control_p95_ms": max_shaped_p95_ms,
            "max_control_p95_budget_ms": max_p95_budget_ms,
            "wireguard_verified": wg_ok,
            "htb_verified": htb_ok,
            "teardown_clean": teardown_clean,
            "interference_detected": interference_detected,
            "cold_reboot_verified": bool(cold_reboot_verified),
            "samples": samples,
        }

        soak_file = out_path / f"soak_{ts_slug}.json"
        latest_file = out_path / Path(DEFAULT_SOAK_REPORT_PATH).name
        write_json_atomic(soak_file, report, mode=0o644)
        write_json_atomic(latest_file, report, mode=0o644)
        report["soak_file"] = str(soak_file)
        report["latest_file"] = str(latest_file)
        return report
    finally:
        lock.release()


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=(
            "30-minute (1800s) WireGuard + HTB QoS soak runner for net_mesh_probe "
            f"(requires {ENV_OPT_IN}=1 and --stage2-active)."
        )
    )
    p.add_argument("--stage2-active", action="store_true", help="Enable Stage 2 soak execution.")
    p.add_argument(
        "--duration",
        type=int,
        default=SOAK_DURATION_S,
        help=f"Soak duration in seconds (default: {SOAK_DURATION_S}, max: {MAX_SOAK_DURATION_S}).",
    )
    p.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_SAMPLE_INTERVAL_SEC,
        help="Seconds between soak ticks (default: 60.0).",
    )
    p.add_argument(
        "--out-dir",
        type=Path,
        default=Path(DEFAULT_RUNTIME_DIR),
        help="Output directory for latest_soak.json.",
    )
    p.add_argument(
        "--rss-budget-mb",
        type=float,
        default=RSS_BUDGET_MB,
        help=f"Combined RSS budget in MB (default: {RSS_BUDGET_MB}).",
    )
    p.add_argument("--wg-iface", default=DEFAULT_WG_IFACE)
    p.add_argument("--wg-local-cidr", default=DEFAULT_WG_LOCAL_CIDR)
    p.add_argument("--wg-peer-cidr", default=DEFAULT_WG_PEER_CIDR)
    p.add_argument("--htb-iface", default=None)
    p.add_argument("--allow-rndis-qdisc", action="store_true")
    p.add_argument("--control-url", default=None)
    p.add_argument("--bulk-url", default=None)
    p.add_argument("--samples", type=int, default=10)
    p.add_argument(
        "--cold-reboot-verified",
        action="store_true",
        help="Record that clean recovery after a cold reboot was verified.",
    )
    p.add_argument("--proc-root", default="/proc")
    p.add_argument("--json", action="store_true", help="Emit JSON report to stdout.")
    return p


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> int:
    args = build_arg_parser().parse_args(argv)
    cfg = ProbeConfig(
        stage2_active=bool(args.stage2_active),
        duration_s=int(args.duration),
        wg_iface=str(args.wg_iface),
        wg_local_cidr=str(args.wg_local_cidr),
        wg_peer_cidr=str(args.wg_peer_cidr),
        htb_iface=args.htb_iface,
        allow_rndis_qdisc=bool(args.allow_rndis_qdisc),
        control_url=args.control_url,
        bulk_url=args.bulk_url,
        benchmark_samples=max(1, int(args.samples)),
    )
    report = run_soak(
        cfg,
        duration_s=int(args.duration),
        interval_sec=args.interval,
        out_dir=args.out_dir,
        rss_budget_mb=args.rss_budget_mb,
        proc_root=args.proc_root,
        cold_reboot_verified=bool(args.cold_reboot_verified),
        env=env,
    )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(
            f"[NET-MESH SOAK] status={report['status']} "
            f"peak_rss={report['peak_total_rss_mb']}MB "
            f"max_p95={report['max_shaped_control_p95_ms']}ms "
            f"netd_resets={report['netd_total_resets']} "
            f"oom={report['new_oom_count']} reason={report['reason']!r}"
        )
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
