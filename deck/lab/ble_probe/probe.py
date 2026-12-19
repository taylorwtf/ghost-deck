#!/usr/bin/env python3
"""Multi-backend isolated BLE capability probe and opt-in passive scanner CLI.

Default mode (no ``--scan``):
  Read-only capability discovery across all four candidate BLE backends
  (``android_cli``, ``linux_hci``, ``wcnss_smd``, ``usb_otg``) without altering
  Bluetooth power state or disturbing ``wlan0``.

Opt-in passive scan mode (``DECK_LAB_BLE_PROBE=1`` plus ``--scan``):
  1. Acquires non-blocking exclusive ``flock`` on ``/data/adb/edge-core/ble_lab.lock``.
  2. Runs read-only capability discovery and selects the first verified backend.
  3. Continuously samples ``wpa_supplicant`` and ``deck_state.json`` Wi-Fi health.
  4. Captures real passive BLE advertisements into a bounded local JSONL ring under
     ``deck/lab/ble_probe/out/ble_ads.jsonl``.
  5. Aborts immediately to ``STANDBY`` and restores prior Bluetooth state if ``wlan0``
     drops, ``wpa_supplicant`` stops responding, the BLE backend disconnects, or
     ``SIGTERM``/``SIGINT`` is received.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent.parent))

from deck.lab.ble_probe import (
    ALL_BACKENDS,
    BACKEND_ANDROID_CLI,
    BACKEND_VERIFIED,
    DEFAULT_ADS_JSONL_PATH,
    DEFAULT_ADS_RING_MAX_BYTES,
    DEFAULT_COEX_POLL_SEC,
    DEFAULT_DECK_STATE_PATH,
    DEFAULT_EVENTS_JSONL_PATH,
    DEFAULT_EVENTS_RING_MAX_BYTES,
    DEFAULT_LOCKFILE,
    DEFAULT_MATRIX_PATH,
    DEFAULT_OUT_DIR,
    DEFAULT_SOAK_REPORT_PATH,
    DEFAULT_STATUS_PATH,
    DEFAULT_WIFI_FRESHNESS_SEC,
    DEFAULT_WPA_SOCK_PATH,
    ENV_OPT_IN,
    SCAN_PRIORITY_ORDER,
    STANDBY_BACKEND_DISCONNECTED,
    STANDBY_LOCK_CONTENDED,
    STANDBY_LOCK_UNAVAILABLE,
    STANDBY_NO_VERIFIED_BACKEND,
    STANDBY_OPT_IN_REQUIRED,
    STANDBY_PERMISSION_DENIED,
    STANDBY_SCAN_COMPLETE,
    STANDBY_SIGNAL_STOP,
    STATE_DISCOVERY_ONLY,
    STATE_SCANNING,
    STATE_STANDBY,
)
from deck.lab.ble_probe.coexistence import WifiCoexistenceMonitor
from deck.lab.ble_probe.discovery import run_capability_discovery
from deck.lab.ble_probe.io_utils import (
    BoundedJsonlRing,
    acquire_exclusive_lock,
    is_opt_in_enabled,
    release_exclusive_lock,
    sample_pipeline_rss_mb,
    utc_iso,
    write_json_atomic,
)
from deck.lab.ble_probe.scanner import (
    BackendDisconnectedError,
    BackendPermissionError,
    BluetoothStateGuard,
    PassiveBleScanner,
    build_scanner_for_backend,
)


def _record_event(ring: BoundedJsonlRing, kind: str, detail: Dict[str, Any]) -> None:
    ring.append(
        {
            "ts": round(time.time(), 6),
            "ts_iso": utc_iso(),
            "kind": kind,
            **detail,
        }
    )


def run_discovery_mode(
    *,
    out_dir: Path = DEFAULT_OUT_DIR,
    lockfile: str = DEFAULT_LOCKFILE,
    write_artifacts: bool = True,
    discovery_fn: Callable[[], Dict[str, Any]] = run_capability_discovery,
) -> Dict[str, Any]:
    """Execute read-only capability discovery without changing radio state."""
    lock_fd: Optional[int] = None
    lock_status = "not_attempted"
    lock_fd, lock_reason = acquire_exclusive_lock(lockfile)
    if lock_fd is not None:
        lock_status = "acquired"
    elif lock_reason == "contended":
        result = {
            "mode": "read_only_discovery",
            "state": STATE_STANDBY,
            "reason": STANDBY_LOCK_CONTENDED,
            "lockfile": lockfile,
            "synthetic_frames": 0,
            "frames_captured": 0,
            "ts_iso": utc_iso(),
        }
        if write_artifacts:
            write_json_atomic(out_dir / DEFAULT_STATUS_PATH.name, result)
        return result
    else:
        # Read-only discovery may run on non-root hosts where /data/adb/edge-core is absent.
        lock_status = f"skipped_readonly:{lock_reason}"

    try:
        matrix = discovery_fn()
        matrix["lockfile"] = lockfile
        matrix["lock_status"] = lock_status
        matrix["state"] = STATE_DISCOVERY_ONLY if matrix.get("scannable_backends") else STATE_STANDBY
        matrix["synthetic_frames"] = 0
        if write_artifacts:
            write_json_atomic(out_dir / DEFAULT_MATRIX_PATH.name, matrix)
        return matrix
    finally:
        release_exclusive_lock(lock_fd)


def run_passive_scan_mode(
    *,
    duration_sec: float = 30.0,
    backend_override: Optional[str] = None,
    out_dir: Path = DEFAULT_OUT_DIR,
    lockfile: str = DEFAULT_LOCKFILE,
    deck_state_path: str = DEFAULT_DECK_STATE_PATH,
    wpa_sock_path: str = DEFAULT_WPA_SOCK_PATH,
    wifi_freshness_sec: float = DEFAULT_WIFI_FRESHNESS_SEC,
    coex_poll_sec: float = DEFAULT_COEX_POLL_SEC,
    ads_max_bytes: int = DEFAULT_ADS_RING_MAX_BYTES,
    events_max_bytes: int = DEFAULT_EVENTS_RING_MAX_BYTES,
    write_soak_report: bool = False,
    env: Optional[Mapping[str, str]] = None,
    discovery_fn: Callable[[], Dict[str, Any]] = run_capability_discovery,
    scanner_factory: Callable[[str, Dict[str, Any]], Optional[PassiveBleScanner]] = build_scanner_for_backend,
    coex_monitor: Optional[WifiCoexistenceMonitor] = None,
    stop_event: Optional[threading.Event] = None,
    install_signal_handlers: bool = True,
) -> Dict[str, Any]:
    """Execute opt-in passive BLE scan with lockfile, coexistence guard, and state restore."""
    out_dir.mkdir(parents=True, exist_ok=True)
    status_path = out_dir / DEFAULT_STATUS_PATH.name
    matrix_path = out_dir / DEFAULT_MATRIX_PATH.name
    ads_ring = BoundedJsonlRing(out_dir / DEFAULT_ADS_JSONL_PATH.name, max_bytes=ads_max_bytes)
    events_ring = BoundedJsonlRing(out_dir / DEFAULT_EVENTS_JSONL_PATH.name, max_bytes=events_max_bytes)

    def _standby_exit(
        reason: str,
        *,
        backend: Optional[str] = None,
        frames: int = 0,
        elapsed: float = 0.0,
        peak_rss_mb: float = 0.0,
        coex_summary: Optional[Dict[str, Any]] = None,
        bt_restore: Optional[Dict[str, Any]] = None,
        discovery_summary: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "mode": "passive_scan",
            "state": STATE_STANDBY,
            "reason": reason,
            "backend": backend,
            "frames_captured": frames,
            "synthetic_frames": 0,
            "elapsed_sec": round(elapsed, 3),
            "peak_total_rss_mb": round(peak_rss_mb, 2),
            "ts_iso": utc_iso(),
            "out_dir": str(out_dir),
            "ads_ring_path": str(ads_ring.path),
        }
        if coex_summary is not None:
            payload["coexistence"] = coex_summary
        if bt_restore is not None:
            payload["bt_state_restore"] = bt_restore
        if discovery_summary is not None:
            payload["backends"] = discovery_summary
        write_json_atomic(status_path, payload)
        _record_event(events_ring, "standby_transition", {"reason": reason, "backend": backend, "frames": frames})
        return payload

    # 1. Explicit opt-in gate (DECK_LAB_BLE_PROBE=1)
    if not is_opt_in_enabled(env):
        return _standby_exit(STANDBY_OPT_IN_REQUIRED)

    # 2. Non-blocking exclusive lockfile (/data/adb/edge-core/ble_lab.lock)
    lock_fd, lock_reason = acquire_exclusive_lock(lockfile)
    if lock_fd is None:
        code = STANDBY_LOCK_CONTENDED if lock_reason == "contended" else STANDBY_LOCK_UNAVAILABLE
        return _standby_exit(code)

    stopper = stop_event if stop_event is not None else threading.Event()
    signal_triggered = {"flag": False}
    prev_sigterm = None
    prev_sigint = None

    if install_signal_handlers and threading.current_thread() is threading.main_thread():
        def _handle_signal(signum: int, _frame: Any) -> None:
            signal_triggered["flag"] = True
            stopper.set()

        prev_sigterm = signal.signal(signal.SIGTERM, _handle_signal)
        prev_sigint = signal.signal(signal.SIGINT, _handle_signal)

    try:
        # 3. Read-only capability discovery
        matrix = discovery_fn()
        write_json_atomic(matrix_path, matrix)
        backends = matrix.get("backends") or {}
        backend_statuses = {k: v.get("status") for k, v in backends.items()}

        if backend_override:
            chosen = backend_override
            b_info = backends.get(chosen) or {}
            if b_info.get("status") != BACKEND_VERIFIED or not b_info.get("can_passive_scan"):
                return _standby_exit(
                    STANDBY_NO_VERIFIED_BACKEND,
                    backend=chosen,
                    discovery_summary=backend_statuses,
                )
        else:
            candidates = [
                b for b in SCAN_PRIORITY_ORDER
                if (backends.get(b) or {}).get("status") == BACKEND_VERIFIED
                and (backends.get(b) or {}).get("can_passive_scan")
            ]
            if not candidates:
                return _standby_exit(
                    STANDBY_NO_VERIFIED_BACKEND,
                    discovery_summary=backend_statuses,
                )
            chosen = candidates[0]

        # 4. Pre-scan WCN3680B Wi-Fi coexistence health check (read-only)
        monitor = coex_monitor or WifiCoexistenceMonitor(
            wpa_sock_path=wpa_sock_path,
            deck_state_path=deck_state_path,
            max_age_sec=wifi_freshness_sec,
        )
        initial_coex = monitor.sample()
        _record_event(events_ring, "coexistence_sample", initial_coex.to_dict())
        if not initial_coex.healthy:
            return _standby_exit(
                initial_coex.standby_reason or STANDBY_WIFI_DROPPED,
                backend=chosen,
                coex_summary=monitor.summary(),
                discovery_summary=backend_statuses,
            )

        # 5. Build passive scanner & capture prior BT state for guaranteed restoration
        scanner = scanner_factory(chosen, matrix)
        if scanner is None:
            return _standby_exit(
                STANDBY_NO_VERIFIED_BACKEND,
                backend=chosen,
                coex_summary=monitor.summary(),
                discovery_summary=backend_statuses,
            )

        android_details = (backends.get(BACKEND_ANDROID_CLI) or {}).get("details") or {}
        prior_enabled = (android_details.get("prior_bt_state") or {}).get("enabled")
        bt_guard = BluetoothStateGuard(
            prior_enabled=prior_enabled,
            cmd_bin=android_details.get("cmd_binary"),
        )
        bt_guard.register_cleanup(scanner.stop)

        frames_captured = 0
        t_start = time.monotonic()
        last_coex_t = t_start
        peak_rss_mb = sample_pipeline_rss_mb()["total_rss_mb"]
        exit_reason = STANDBY_SCAN_COMPLETE

        with bt_guard:
            try:
                scanner.start()
            except BackendPermissionError:
                return _standby_exit(
                    STANDBY_PERMISSION_DENIED,
                    backend=chosen,
                    peak_rss_mb=peak_rss_mb,
                    coex_summary=monitor.summary(),
                    bt_restore=bt_guard.restore(),
                    discovery_summary=backend_statuses,
                )
            except BackendDisconnectedError:
                return _standby_exit(
                    STANDBY_BACKEND_DISCONNECTED,
                    backend=chosen,
                    peak_rss_mb=peak_rss_mb,
                    coex_summary=monitor.summary(),
                    bt_restore=bt_guard.restore(),
                    discovery_summary=backend_statuses,
                )

            _record_event(events_ring, "scan_started", {"backend": chosen, "duration_sec": duration_sec})
            write_json_atomic(
                status_path,
                {
                    "mode": "passive_scan",
                    "state": STATE_SCANNING,
                    "backend": chosen,
                    "frames_captured": 0,
                    "synthetic_frames": 0,
                    "ts_iso": utc_iso(),
                },
            )

            while not stopper.is_set():
                now_mono = time.monotonic()
                elapsed = now_mono - t_start
                if duration_sec > 0 and elapsed >= duration_sec:
                    exit_reason = STANDBY_SCAN_COMPLETE
                    break

                # Continuous WCN3680B Wi-Fi coexistence health check
                if now_mono - last_coex_t >= coex_poll_sec:
                    last_coex_t = now_mono
                    sample = monitor.sample()
                    _record_event(events_ring, "coexistence_sample", sample.to_dict())
                    peak_rss_mb = max(peak_rss_mb, sample_pipeline_rss_mb()["total_rss_mb"])
                    if not sample.healthy:
                        exit_reason = sample.standby_reason or STANDBY_WIFI_DROPPED
                        break

                remaining = max(0.05, min(0.5, (duration_sec - elapsed) if duration_sec > 0 else 0.5))
                try:
                    batch = scanner.poll(timeout=remaining)
                except BackendDisconnectedError:
                    exit_reason = STANDBY_BACKEND_DISCONNECTED
                    break
                except BackendPermissionError:
                    exit_reason = STANDBY_PERMISSION_DENIED
                    break

                for rec in batch:
                    ads_ring.append(rec)
                    frames_captured += 1

            if signal_triggered["flag"]:
                exit_reason = STANDBY_SIGNAL_STOP

        elapsed_total = time.monotonic() - t_start
        peak_rss_mb = max(peak_rss_mb, sample_pipeline_rss_mb()["total_rss_mb"])
        restore_info = bt_guard.restore()
        coex_summary = monitor.summary()

        result = _standby_exit(
            exit_reason,
            backend=chosen,
            frames=frames_captured,
            elapsed=elapsed_total,
            peak_rss_mb=peak_rss_mb,
            coex_summary=coex_summary,
            bt_restore=restore_info,
            discovery_summary=backend_statuses,
        )

        if write_soak_report:
            soak_payload = {
                "status": "PASS" if (exit_reason == STANDBY_SCAN_COMPLETE and coex_summary["continuous_wifi_live"]) else "FAIL",
                "backend": chosen,
                "duration_nominal_sec": duration_sec,
                "elapsed_sec": round(elapsed_total, 2),
                "frames_captured": frames_captured,
                "synthetic_frames": 0,
                "peak_total_rss_mb": round(peak_rss_mb, 2),
                "coexistence": coex_summary,
                "exit_reason": exit_reason,
                "ts_iso": utc_iso(),
            }
            write_json_atomic(out_dir / DEFAULT_SOAK_REPORT_PATH.name, soak_payload)

        return result
    finally:
        if prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)
        if prev_sigint is not None:
            signal.signal(signal.SIGINT, prev_sigint)
        release_exclusive_lock(lock_fd)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ble_probe",
        description=(
            "Isolated multi-backend BLE capability probe (read-only by default) "
            f"and opt-in passive scanner ({ENV_OPT_IN}=1 --scan)."
        ),
    )
    parser.add_argument(
        "--scan",
        action="store_true",
        help=f"Enable opt-in passive BLE scanning (requires {ENV_OPT_IN}=1).",
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=30.0,
        help="Passive scan duration in seconds (default: 30.0; use 1800 for 30-min soak).",
    )
    parser.add_argument(
        "--backend",
        choices=list(ALL_BACKENDS),
        default=None,
        help="Optional backend override for passive scanning.",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help=f"Directory for local JSON/JSONL artifacts (default: {DEFAULT_OUT_DIR}).",
    )
    parser.add_argument(
        "--lockfile",
        default=DEFAULT_LOCKFILE,
        help=f"Exclusive flock path (default: {DEFAULT_LOCKFILE}).",
    )
    parser.add_argument(
        "--deck-state",
        default=DEFAULT_DECK_STATE_PATH,
        help=f"Path to deck_state.json for Wi-Fi coexistence checks (default: {DEFAULT_DECK_STATE_PATH}).",
    )
    parser.add_argument(
        "--wpa-sock",
        default=DEFAULT_WPA_SOCK_PATH,
        help=f"Path to wpa_supplicant ctrl socket (default: {DEFAULT_WPA_SOCK_PATH}).",
    )
    parser.add_argument(
        "--coex-interval",
        type=float,
        default=DEFAULT_COEX_POLL_SEC,
        help=f"Wi-Fi coexistence health check interval in seconds (default: {DEFAULT_COEX_POLL_SEC}).",
    )
    parser.add_argument(
        "--ads-max-bytes",
        type=int,
        default=DEFAULT_ADS_RING_MAX_BYTES,
        help=f"Maximum byte cap for ble_ads.jsonl ring (default: {DEFAULT_ADS_RING_MAX_BYTES}).",
    )
    parser.add_argument(
        "--soak-report",
        action="store_true",
        help="Write latest_soak.json summary for graduation gate evaluation.",
    )
    parser.add_argument(
        "--no-write",
        action="store_true",
        help="Do not write capability_matrix.json during read-only discovery.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.scan:
        result = run_passive_scan_mode(
            duration_sec=args.duration,
            backend_override=args.backend,
            out_dir=args.out_dir,
            lockfile=args.lockfile,
            deck_state_path=args.deck_state,
            wpa_sock_path=args.wpa_sock,
            coex_poll_sec=args.coex_interval,
            ads_max_bytes=args.ads_max_bytes,
            write_soak_report=args.soak_report or args.duration >= 60.0,
        )
    else:
        result = run_discovery_mode(
            out_dir=args.out_dir,
            lockfile=args.lockfile,
            write_artifacts=not args.no_write,
        )

    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
