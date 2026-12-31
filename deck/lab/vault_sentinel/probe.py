#!/usr/bin/env python3
"""Dual tracepoint sentinel & signed RF vault lab probe CLI.

Requires explicit opt-in ``DECK_LAB_VAULT_SENTINEL=1``. Without it, exits cleanly
with status ``0``, reports ``STANDBY_OPT_IN_DISABLED``, and writes zero
synthetic records.

Capabilities:
1. Read-only preflight probe for ``/dev/hwrng``, ``debugfs``/``tracefs``
   tracepoint subsystems, ``ring_manifest`` in ``rf.db``, ``cpufreq``/``devfreq``,
   and combined pipeline RSS.
2. Signed RF vault sealing (``--seal-vault``): seals newly completed
   ``ring_manifest`` segments into an append-only hash-chained HMAC-SHA256 ledger
   seeded strictly from ``/dev/hwrng``.
3. Bounded tracepoint sentinel (``--sentinel-seconds N``): monitors curated
   ``irq``, ``sched``, ``net``, and ``power`` tracepoints, detects rate anomalies
   alongside ``cpufreq``/``devfreq`` snapshots, and guarantees clean teardown.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple, Union

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.vault_sentinel import (
    DEFAULT_HWRNG_PATH,
    DEFAULT_LEDGER_PATH,
    DEFAULT_LOCK_PATH,
    DEFAULT_OUT_CAP_BYTES,
    DEFAULT_OUT_DIR,
    DEFAULT_PROBE_REPORT_PATH,
    DEFAULT_RFDB_PATH,
    DEFAULT_RING_DIR,
    DEFAULT_STATUS_PATH,
    DEFAULT_USB_RING_DIR,
    ENV_OPT_IN,
    RSS_BUDGET_MB,
    STANDBY_STATES,
    STATE_DEGRADED_LEDGER_CORRUPT,
    STATE_LIVE_VAULT_SEALED,
    STATE_PREFLIGHT_DEGRADED,
    STATE_PREFLIGHT_READY,
    STATE_STANDBY_LOCK_CONTENTION,
    STATE_STANDBY_NO_DEBUGFS,
    STATE_STANDBY_NO_HWRNG,
    STATE_STANDBY_OPT_IN_DISABLED,
    UNVERIFIED_HARDWARE_ASSUMPTIONS,
)
from deck.lab.vault_sentinel.io_utils import (
    acquire_exclusive_lock,
    is_opt_in_enabled,
    measure_pipeline_rss_mb,
    release_exclusive_lock,
    utc_iso,
    write_json_atomic,
)
from deck.lab.vault_sentinel.sentinel import (
    TracepointSentinel,
    collect_cpufreq_snapshot,
    collect_devfreq_snapshot,
    probe_debugfs_tracing,
)
from deck.lab.vault_sentinel.vault_ledger import (
    probe_hwrng,
    probe_ring_manifest,
    seal_ring_manifest,
)


def build_status_snapshot(
    state: str,
    reason: str,
    hwrng_ready: Optional[bool] = None,
    debugfs_ready: Optional[bool] = None,
    ring_manifest_ready: Optional[bool] = None,
    rss_mb: Optional[float] = None,
) -> Dict[str, Any]:
    """Build a standardized ZERO-MOCK status snapshot."""
    return {
        "ts": utc_iso(),
        "state": state,
        "reason": reason,
        "hwrng_ready": hwrng_ready,
        "debugfs_ready": debugfs_ready,
        "ring_manifest_ready": ring_manifest_ready,
        "rss_mb": rss_mb,
        "synthetic_records": 0,
    }


def run_capability_preflight(
    hwrng_path: Union[str, Path] = DEFAULT_HWRNG_PATH,
    tracing_dir: Optional[Union[str, Path]] = None,
    proc_mounts_path: Union[str, Path] = "/proc/mounts",
    rfdb_path: Union[str, Path] = DEFAULT_RFDB_PATH,
    ring_dirs: Sequence[Union[str, Path]] = (DEFAULT_RING_DIR, DEFAULT_USB_RING_DIR),
    sys_root: Union[str, Path] = "/sys",
    proc_root: Union[str, Path] = "/proc",
) -> Dict[str, Any]:
    """Run read-only capability preflight without crashing on missing interfaces."""
    hwrng = probe_hwrng(hwrng_path=hwrng_path)
    debugfs = probe_debugfs_tracing(
        tracing_dir=tracing_dir,
        proc_mounts_path=proc_mounts_path,
    )
    manifest = probe_ring_manifest(rfdb_path=rfdb_path, ring_dirs=ring_dirs)
    cpufreq = collect_cpufreq_snapshot(sys_root=sys_root)
    devfreq = collect_devfreq_snapshot(sys_root=sys_root)
    rss_mb, rss_breakdown = measure_pipeline_rss_mb(proc_root=str(proc_root))

    hwrng_ok = bool(hwrng["live_read_ok"])
    debugfs_ok = bool(debugfs["state"] == "DEBUGFS_READY")
    manifest_ok = bool(manifest["accessible"])

    if hwrng_ok and debugfs_ok and manifest_ok:
        state = STATE_PREFLIGHT_READY
        reason = "all_interfaces_verified"
    elif not hwrng_ok and not debugfs_ok:
        state = STATE_STANDBY_NO_DEBUGFS
        reason = "missing_hwrng_and_debugfs"
    elif not hwrng_ok:
        state = STATE_STANDBY_NO_HWRNG
        reason = f"hwrng_unavailable:{hwrng.get('error')}"
    elif not debugfs_ok:
        state = STATE_STANDBY_NO_DEBUGFS
        reason = f"debugfs_unavailable:{debugfs.get('reason')}"
    else:
        state = STATE_PREFLIGHT_DEGRADED
        reason = f"ring_manifest_unavailable:{manifest.get('error')}"

    return {
        "ts": utc_iso(),
        "state": state,
        "reason": reason,
        "hwrng": hwrng,
        "debugfs": debugfs,
        "ring_manifest": manifest,
        "cpufreq": cpufreq,
        "devfreq": devfreq,
        "rss": {
            "combined_rss_mb": rss_mb,
            "budget_mb": RSS_BUDGET_MB,
            "within_budget": rss_mb < RSS_BUDGET_MB,
            "processes": rss_breakdown,
        },
        "unverified_hardware_assumptions": list(UNVERIFIED_HARDWARE_ASSUMPTIONS),
        "synthetic_records": 0,
    }


def run_probe(
    out_dir: Union[str, Path] = DEFAULT_OUT_DIR,
    env: Optional[Mapping[str, str]] = None,
    hwrng_path: Union[str, Path] = DEFAULT_HWRNG_PATH,
    tracing_dir: Optional[Union[str, Path]] = None,
    proc_mounts_path: Union[str, Path] = "/proc/mounts",
    rfdb_path: Union[str, Path] = DEFAULT_RFDB_PATH,
    ring_dirs: Sequence[Union[str, Path]] = (DEFAULT_RING_DIR, DEFAULT_USB_RING_DIR),
    sys_root: Union[str, Path] = "/sys",
    proc_root: Union[str, Path] = "/proc",
    lock_path: Optional[Union[str, Path]] = None,
    preflight_only: bool = False,
    seal_vault: bool = False,
    sentinel_seconds: float = 0.0,
    poll_interval: float = 1.0,
    max_out_bytes: int = DEFAULT_OUT_CAP_BYTES,
    max_ledger_epoch_bytes: Optional[int] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Execute the opt-in vault_sentinel lab probe and return ``(exit_code, report)``."""
    out_path = Path(out_dir)
    status_path = out_path / DEFAULT_STATUS_PATH.name
    probe_report_path = out_path / DEFAULT_PROBE_REPORT_PATH.name
    effective_lock = (
        Path(lock_path)
        if lock_path is not None
        else (out_path / DEFAULT_LOCK_PATH.name)
    )

    # 1. Explicit opt-in guard
    if not is_opt_in_enabled(env):
        snap = build_status_snapshot(
            state=STATE_STANDBY_OPT_IN_DISABLED,
            reason=f"{ENV_OPT_IN}=1 is required to run the vault_sentinel lab spike",
        )
        write_json_atomic(status_path, snap)
        report = {
            "ts": utc_iso(),
            "state": STATE_STANDBY_OPT_IN_DISABLED,
            "reason": snap["reason"],
            "synthetic_records": 0,
            "status": snap,
            "preflight": None,
            "vault_seal": None,
            "sentinel_soak": None,
        }
        write_json_atomic(probe_report_path, report)
        return 0, report

    # 2. Non-blocking exclusive flock guard
    lock_fd = acquire_exclusive_lock(effective_lock)
    if lock_fd is None:
        snap = build_status_snapshot(
            state=STATE_STANDBY_LOCK_CONTENTION,
            reason=f"another vault_sentinel instance holds {effective_lock}",
        )
        write_json_atomic(status_path, snap)
        report = {
            "ts": utc_iso(),
            "state": STATE_STANDBY_LOCK_CONTENTION,
            "reason": snap["reason"],
            "synthetic_records": 0,
            "status": snap,
            "preflight": None,
            "vault_seal": None,
            "sentinel_soak": None,
        }
        write_json_atomic(probe_report_path, report)
        return 0, report

    try:
        # 3. Read-only capability preflight
        preflight = run_capability_preflight(
            hwrng_path=hwrng_path,
            tracing_dir=tracing_dir,
            proc_mounts_path=proc_mounts_path,
            rfdb_path=rfdb_path,
            ring_dirs=ring_dirs,
            sys_root=sys_root,
            proc_root=proc_root,
        )
        rss_mb = preflight["rss"]["combined_rss_mb"]
        hwrng_ok = bool(preflight["hwrng"]["live_read_ok"])
        debugfs_ok = bool(preflight["debugfs"]["state"] == "DEBUGFS_READY")
        manifest_ok = bool(preflight["ring_manifest"]["accessible"])

        vault_seal_res: Optional[Dict[str, Any]] = None
        sentinel_res: Optional[Dict[str, Any]] = None
        final_state = preflight["state"]
        final_reason = preflight["reason"]

        if not preflight_only:
            if seal_vault:
                if not manifest_ok:
                    manifest_err = (
                        preflight["ring_manifest"].get("error")
                        or "ring_manifest_inaccessible"
                    )
                    vault_seal_res = {
                        "ts": utc_iso(),
                        "state": STATE_PREFLIGHT_DEGRADED,
                        "reason": f"ring_manifest_unavailable:{manifest_err}",
                        "sealed_new": 0,
                        "total_sealed": 0,
                        "skipped": [],
                        "key_id": None,
                        "ledger_path": str(out_path / DEFAULT_LEDGER_PATH.name),
                        "synthetic_records": 0,
                    }
                else:
                    vault_seal_res = seal_ring_manifest(
                        out_dir=out_path,
                        rfdb_path=rfdb_path,
                        ring_dirs=ring_dirs,
                        hwrng_path=hwrng_path,
                        max_epoch_bytes=max_ledger_epoch_bytes,
                        lock_path=effective_lock,
                        lock_held=True,
                    )
                if (
                    vault_seal_res["state"]
                    in (
                        STATE_LIVE_VAULT_SEALED,
                        STATE_DEGRADED_LEDGER_CORRUPT,
                        STATE_STANDBY_NO_HWRNG,
                    )
                    or preflight["state"] not in STANDBY_STATES
                ):
                    final_state = vault_seal_res["state"]
                    final_reason = vault_seal_res["reason"]

            if sentinel_seconds > 0 or sentinel_seconds < 0:
                sentinel = TracepointSentinel(
                    out_dir=out_path,
                    tracing_dir=tracing_dir,
                    sys_root=sys_root,
                    proc_root=proc_root,
                    poll_interval=poll_interval,
                    max_out_bytes=max_out_bytes,
                )
                dur = None if sentinel_seconds < 0 else sentinel_seconds
                sentinel_res = sentinel.run(duration_seconds=dur, install_signals=True)
                final_state = sentinel_res["state"]
                final_reason = sentinel_res["reason"]

        snap = build_status_snapshot(
            state=final_state,
            reason=final_reason,
            hwrng_ready=hwrng_ok,
            debugfs_ready=debugfs_ok,
            ring_manifest_ready=manifest_ok,
            rss_mb=rss_mb,
        )
        write_json_atomic(status_path, snap)
        report = {
            "ts": utc_iso(),
            "state": final_state,
            "reason": final_reason,
            "synthetic_records": 0,
            "status": snap,
            "preflight": preflight,
            "vault_seal": vault_seal_res,
            "sentinel_soak": sentinel_res,
        }
        write_json_atomic(probe_report_path, report)
        return 0, report
    finally:
        release_exclusive_lock(lock_fd)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Isolated dual tracepoint sentinel and signed RF vault lab probe."
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Output directory for status.json, vault_ledger.jsonl, anomalies.jsonl, etc.",
    )
    parser.add_argument(
        "--preflight-only", action="store_true", help="Run read-only preflight only."
    )
    parser.add_argument(
        "--seal-vault",
        action="store_true",
        help="Seal completed ring_manifest segments into the signed hash-chained ledger.",
    )
    parser.add_argument(
        "--sentinel-seconds",
        type=float,
        default=0.0,
        help="Run tracepoint sentinel for N seconds (0 = skip, <0 = run until SIGTERM/SIGINT).",
    )
    parser.add_argument(
        "--poll-interval", type=float, default=1.0, help="Sentinel poll interval (s)."
    )
    parser.add_argument("--max-out-bytes", type=int, default=DEFAULT_OUT_CAP_BYTES)
    parser.add_argument(
        "--max-ledger-epoch-bytes",
        type=int,
        default=None,
        help="Optional byte threshold for checkpointed ledger epoch rollover (default: disabled).",
    )
    parser.add_argument("--hwrng-path", default=DEFAULT_HWRNG_PATH)
    parser.add_argument("--tracing-dir", default=None)
    parser.add_argument("--proc-mounts", default="/proc/mounts")
    parser.add_argument("--rfdb-path", default=DEFAULT_RFDB_PATH)
    parser.add_argument("--ring-dir", action="append", dest="ring_dirs", default=None)
    parser.add_argument("--sys-root", default="/sys")
    parser.add_argument("--proc-root", default="/proc")
    parser.add_argument(
        "--json", action="store_true", help="Emit JSON report to stdout."
    )
    args = parser.parse_args(argv)

    ring_dirs = (
        tuple(args.ring_dirs)
        if args.ring_dirs
        else (DEFAULT_RING_DIR, DEFAULT_USB_RING_DIR)
    )
    exit_code, report = run_probe(
        out_dir=args.out_dir,
        hwrng_path=args.hwrng_path,
        tracing_dir=args.tracing_dir,
        proc_mounts_path=args.proc_mounts,
        rfdb_path=args.rfdb_path,
        ring_dirs=ring_dirs,
        sys_root=args.sys_root,
        proc_root=args.proc_root,
        preflight_only=args.preflight_only,
        seal_vault=args.seal_vault,
        sentinel_seconds=args.sentinel_seconds,
        poll_interval=args.poll_interval,
        max_out_bytes=args.max_out_bytes,
        max_ledger_epoch_bytes=args.max_ledger_epoch_bytes,
    )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(
            f"[VAULT-SENTINEL PROBE] state={report['state']} "
            f"reason={report['reason']} synthetic_records={report['synthetic_records']}"
        )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
