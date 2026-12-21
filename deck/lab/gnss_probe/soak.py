#!/usr/bin/env python3
"""20-minute combined production + lab RSS & OOM soak runner for GNSS lab Gate 2.

Runs ``SelfHealingGnssCapture`` across a 20-minute (1200s) window while sampling
combined ``PRODUCTION_PROC_PATTERNS`` + ``LAB_PROC_PATTERNS`` RSS and kernel
``dmesg`` OOM events via ``deck/lab/soak.py``, writing ``soak_<UTC>.json`` and
``latest_soak.json`` into ``out_dir`` for ``deck/lab/gnss_probe/gates.py``.

Guardrails:
- Explicit opt-in: requires ``DECK_LAB_GNSS_PROBE=1``.
- Single-instance exclusive ``flock`` lockfile.
- ZERO-MOCK: never fabricates GNSS fixes, RSS, or OOM events.
- Deterministic teardown on ``SIGINT``, ``SIGTERM``, or soak completion.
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
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple

if __package__ in (None, ""):  # pragma: no cover - direct script execution inside chroot
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.gnss_probe import (
    DEFAULT_LOCK_PATH,
    DEFAULT_OUT_DIR,
    ENV_OPT_IN,
    LAB_PROC_PATTERNS,
    PRODUCTION_PROC_PATTERNS,
    RSS_BUDGET_MB,
    STATE_STANDBY_LOCK_CONTENTION,
    STATE_STANDBY_NO_USB_SERIAL,
    STATE_STANDBY_OPT_IN_DISABLED,
    STATE_STANDBY_USB_PERM_DENIED,
)
from deck.lab.gnss_probe.io_utils import (
    acquire_exclusive_lock,
    is_opt_in_enabled,
    release_exclusive_lock,
)
from deck.lab.gnss_probe.nmea_capture import SelfHealingGnssCapture
from deck.lab.gnss_probe.probe import scan_serial_devices
from deck.lab.soak import (
    DEFAULT_SOAK_INTERVAL_SEC,
    check_dmesg_oom,
    run_soak,
    sample_combined_rss,
)

DEFAULT_GNSS_SOAK_DURATION_SEC = 20 * 60.0  # 1200s


def run_gnss_soak(
    *,
    out_dir: Path = DEFAULT_OUT_DIR,
    duration_sec: float = DEFAULT_GNSS_SOAK_DURATION_SEC,
    interval_sec: float = DEFAULT_SOAK_INTERVAL_SEC,
    rss_budget_mb: float = RSS_BUDGET_MB,
    env: Optional[Mapping[str, str]] = None,
    dev_root: str = "/dev",
    proc_root: str = "/proc",
    lock_path: Optional[Path] = None,
    device_override: Optional[str] = None,
    baud: int = 9600,
    access_fn: Callable[[str, int], bool] = os.access,
    reader_factory: Optional[Callable[[str, int], Any]] = None,
    sample_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    oom_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    clock_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    hold_lock: bool = True,
    install_signals: bool = True,
) -> Tuple[int, Dict[str, Any]]:
    """Run ``SelfHealingGnssCapture`` across a soak window and write ``latest_soak.json``."""
    out_path = Path(out_dir)
    effective_lock = Path(lock_path) if lock_path is not None else (out_path / DEFAULT_LOCK_PATH.name)

    if not is_opt_in_enabled(env):
        return 0, {
            "status": "STANDBY",
            "state": STATE_STANDBY_OPT_IN_DISABLED,
            "reason": f"{ENV_OPT_IN}=1 is required to run the GNSS lab soak",
        }

    lock_fd: Optional[int] = None
    if hold_lock:
        lock_fd = acquire_exclusive_lock(effective_lock)
        if lock_fd is None:
            return 0, {
                "status": "STANDBY",
                "state": STATE_STANDBY_LOCK_CONTENTION,
                "reason": f"another gnss_probe instance holds {effective_lock}",
            }

    stop_event = threading.Event()
    prev_sigterm = None
    prev_sigint = None
    signals_installed = False

    def _find_device() -> Tuple[Optional[str], str]:
        if device_override:
            if not os.path.exists(device_override):
                return None, STATE_STANDBY_NO_USB_SERIAL
            if not (access_fn(device_override, os.R_OK) and access_fn(device_override, os.W_OK)):
                return None, STATE_STANDBY_USB_PERM_DENIED
            return device_override, "USB_SERIAL_READY"
        scan = scan_serial_devices(dev_root=dev_root, access_fn=access_fn)
        if scan["usable_devices"]:
            return scan["usable_devices"][0], "USB_SERIAL_READY"
        return None, scan["state"]

    capture = SelfHealingGnssCapture(
        out_dir=out_path,
        baud=baud,
        device_finder=_find_device,
        reader_factory=reader_factory,
    )

    def _handle_stop(signum: int, _frame: Any) -> None:
        stop_event.set()
        capture.request_stop(signum, _frame)

    if install_signals and threading.current_thread() is threading.main_thread():
        prev_sigterm = signal.signal(signal.SIGTERM, _handle_stop)
        prev_sigint = signal.signal(signal.SIGINT, _handle_stop)
        signals_installed = True

    capture_snap: Dict[str, Any] = {}
    capture_err: Optional[str] = None

    def _capture_worker() -> None:
        nonlocal capture_snap, capture_err
        try:
            capture_snap = capture.run(duration_seconds=None, install_signals=False)
        except Exception as exc:  # pragma: no cover - defensive guard
            capture_err = str(exc)

    worker = threading.Thread(target=_capture_worker, daemon=True)
    worker.start()

    effective_sample_fn = (
        sample_fn
        if sample_fn is not None
        else lambda: sample_combined_rss(
            proc_root=proc_root,
            production_patterns=PRODUCTION_PROC_PATTERNS,
            lab_patterns=LAB_PROC_PATTERNS + ("gnss_probe/soak.py", "gnss_probe.soak"),
        )
    )
    effective_oom_fn = oom_fn if oom_fn is not None else check_dmesg_oom

    def _on_tick(_idx: int, _elapsed: float) -> Dict[str, Any]:
        return {
            "gnss_state": capture.last_state,
            "fix_count": capture.fix_count,
        }

    try:
        report = run_soak(
            out_dir=out_path,
            duration_sec=duration_sec,
            interval_sec=interval_sec,
            min_duration_sec=duration_sec,
            rss_budget_mb=rss_budget_mb,
            proc_root=proc_root,
            production_patterns=PRODUCTION_PROC_PATTERNS,
            lab_patterns=LAB_PROC_PATTERNS + ("gnss_probe/soak.py", "gnss_probe.soak"),
            sample_fn=effective_sample_fn,
            oom_fn=effective_oom_fn,
            on_tick=_on_tick,
            clock_fn=clock_fn,
            sleep_fn=sleep_fn,
            stop_event=stop_event,
            write_files=False,
        )
    finally:
        capture.request_stop()
        worker.join(timeout=5.0)
        if signals_installed:
            if prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)
            if prev_sigint is not None:
                signal.signal(signal.SIGINT, prev_sigint)
        if lock_fd is not None:
            release_exclusive_lock(lock_fd)

    report["module"] = "gnss_probe"
    report["gnss_capture"] = {
        "fix_count": capture.fix_count,
        "final_state": capture_snap.get("state", capture.last_state),
        "error": capture_err,
    }
    ts_slug = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    soak_file = out_path / f"soak_{ts_slug}.json"
    latest_file = out_path / "latest_soak.json"
    from deck.lab.runtime import write_json_atomic

    write_json_atomic(soak_file, report, dir_mode=0o700)
    write_json_atomic(latest_file, report, dir_mode=0o700)
    report["soak_file"] = str(soak_file)
    report["latest_file"] = str(latest_file)
    return (0 if report["status"] == "PASS" else 1), report


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="20-minute RSS & OOM soak runner for GNSS lab Gate 2."
    )
    p.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    p.add_argument(
        "--duration",
        type=float,
        default=DEFAULT_GNSS_SOAK_DURATION_SEC,
        help="Soak duration in seconds (default: 1200 = 20 min).",
    )
    p.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_SOAK_INTERVAL_SEC,
        help="Seconds between RSS/telemetry samples (default: 60).",
    )
    p.add_argument(
        "--rss-budget-mb",
        type=float,
        default=RSS_BUDGET_MB,
        help="Combined production + lab RSS budget in MiB (default: 350).",
    )
    p.add_argument("--device", default=None, help="Explicit USB serial device path.")
    p.add_argument("--baud", type=int, default=9600)
    p.add_argument("--dev-root", default="/dev")
    p.add_argument("--proc-root", default="/proc")
    p.add_argument("--json", action="store_true", help="Emit JSON report to stdout.")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    code, report = run_gnss_soak(
        out_dir=args.out_dir,
        duration_sec=args.duration,
        interval_sec=args.interval,
        rss_budget_mb=args.rss_budget_mb,
        dev_root=args.dev_root,
        proc_root=args.proc_root,
        device_override=args.device,
        baud=args.baud,
    )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(
            f"[GNSS-LAB SOAK] status={report['status']} "
            f"peak_total={report.get('peak_total_rss_mb')}MB "
            f"oom={len(report.get('new_oom_events') or [])} "
            f"latest={report.get('latest_file')}"
        )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
