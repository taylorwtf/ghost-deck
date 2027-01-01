#!/usr/bin/env python3
"""Stage B opt-in RF-correlated optical witness worker.

Gated behind ``DECK_LAB_OPTICAL_PROBE=1``. When unset, stays in ``STANDBY``
(``STANDBY_OPT_IN_REQUIRED``) with zero hardware capture.

Uses ``deck/lab/runtime.py``:
- ``LabInstanceLock`` for single-instance ``flock`` enforcement
  (``STANDBY_LOCK_CONTENDED`` on duplicate invocation, clean release on exit
  or ``SIGINT``/``SIGTERM``).
- ``RotatingJsonlWriter`` to cap aggregate JSONL storage under
  ``/data/local/lab/optical_probe/`` (default 10 MiB total across samples +
  witness streams).
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

if __package__ in (None, ""):
    sys.path.insert(
        0,
        os.path.dirname(
            os.path.dirname(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            )
        ),
    )

from deck.lab.optical_probe import (
    DEFAULT_MAX_JSONL_BYTES,
    DEFAULT_WATCHDOG_STATE,
    ENV_OPT_IN,
    MODULE_NAME,
    REASON_LOCK_CONTENDED,
    REASON_OPT_IN_REQUIRED,
    STATUS_LIVE,
    STATUS_STANDBY,
    atomic_write_json,
    get_bridge_dir,
    is_opt_in_enabled,
)
from deck.lab.optical_probe.backends import (
    DEFAULT_BRIDGE_MAX_FUTURE_SKEW_SEC,
    DEFAULT_BRIDGE_STALE_SEC,
    BaseOpticalBackend,
    create_backend,
)
from deck.lab.optical_probe.correlator import (
    DEFAULT_CORRELATION_WINDOW_SEC,
    OpticalWitnessCorrelator,
    WatchdogAlertTailer,
)
from deck.lab.runtime import (
    EVENT_LOG_DEGRADED,
    EVENT_LOG_IO_ERROR_PREFIX,
    EVENT_LOG_NON_REGULAR,
    EVENT_LOG_OK,
    EVENT_LOG_SERIALIZATION_ERROR,
    EVENT_LOG_UNSAFE_SYMLINK,
    JsonlAppendResult,
    LabInstanceLock,
    RotatingJsonlWriter,
    lab_runtime_dir,
)
from deck.lab.validation import (
    argparse_int,
    argparse_non_negative_float,
    argparse_positive_float,
    require_bounded_float,
)

# Minimum aggregate JSONL cap (10 KiB) so the 70/30 split (7168 / 3072 bytes)
# preserves backup_count=2 with segment_cap >= 1024 bytes on both streams.
MIN_TOTAL_JSONL_BYTES = 10240


class OpticalWitnessWorker:
    """Isolated Stage B optical witness runner."""

    def __init__(
        self,
        *,
        runtime_dir: Optional[Path] = None,
        lock_file: Optional[Path] = None,
        state_file: Optional[Path] = None,
        samples_jsonl: Optional[Path] = None,
        witness_jsonl: Optional[Path] = None,
        watchdog_state_path: str = DEFAULT_WATCHDOG_STATE,
        backend_mode: str = "auto",
        device_path: Optional[str] = None,
        dev_root: str = "/dev",
        bridge_dir: Optional[str] = None,
        stale_sec: float = DEFAULT_BRIDGE_STALE_SEC,
        max_future_skew_sec: float = DEFAULT_BRIDGE_MAX_FUTURE_SKEW_SEC,
        window_sec: float = DEFAULT_CORRELATION_WINDOW_SEC,
        interval_sec: float = 1.0,
        max_total_bytes: int = DEFAULT_MAX_JSONL_BYTES,
        env: Optional[Mapping[str, str]] = None,
        backend: Optional[BaseOpticalBackend] = None,
    ) -> None:
        self.env = os.environ if env is None else env
        self.runtime_dir = (
            Path(runtime_dir)
            if runtime_dir is not None
            else lab_runtime_dir(MODULE_NAME, env=self.env)
        )
        self.lock_file = (
            Path(lock_file)
            if lock_file is not None
            else self.runtime_dir / "optical_probe.lock"
        )
        self.state_file = (
            Path(state_file)
            if state_file is not None
            else self.runtime_dir / "optical_state.json"
        )
        self.samples_jsonl = (
            Path(samples_jsonl)
            if samples_jsonl is not None
            else self.runtime_dir / "optical_samples.jsonl"
        )
        self.witness_jsonl = (
            Path(witness_jsonl)
            if witness_jsonl is not None
            else self.runtime_dir / "optical_witness.jsonl"
        )
        self.watchdog_state_path = watchdog_state_path
        self.backend_mode = backend_mode
        self.device_path = device_path
        self.dev_root = dev_root
        self.bridge_dir = (
            bridge_dir if bridge_dir is not None else get_bridge_dir(env=self.env)
        )
        self.stale_sec = require_bounded_float(
            stale_sec, "stale_sec", min_value=1.0, clamp=True
        )
        self.max_future_skew_sec = require_bounded_float(
            max_future_skew_sec, "max_future_skew_sec", min_value=0.0, clamp=True
        )
        self.window_sec = require_bounded_float(
            window_sec, "window_sec", min_value=1.0, clamp=True
        )
        self.interval_sec = require_bounded_float(
            interval_sec, "interval_sec", min_value=0.05, clamp=True
        )
        self.max_total_bytes = max(MIN_TOTAL_JSONL_BYTES, int(max_total_bytes))
        self._injected_backend = backend
        self._stop_requested = False
        self._stop_event = threading.Event()

        # Split aggregate JSONL cap cleanly so samples_cap + witness_cap == max_total_bytes
        # and both streams retain backup_count=2 with segment_cap >= 1024 bytes.
        samples_cap = int(self.max_total_bytes * 0.7)
        witness_cap = self.max_total_bytes - samples_cap
        self.samples_writer = RotatingJsonlWriter(
            self.samples_jsonl, max_total_bytes=samples_cap
        )
        self.witness_writer = RotatingJsonlWriter(
            self.witness_jsonl, max_total_bytes=witness_cap
        )
        self._reset_write_health()

    def _reset_write_health(self) -> None:
        self._samples_log_status: str = EVENT_LOG_OK
        self._samples_log_error: Optional[str] = None
        self._samples_log_errno: Optional[int] = None
        self._samples_log_dropped: int = 0

        self._witness_log_status: str = EVENT_LOG_OK
        self._witness_log_error: Optional[str] = None
        self._witness_log_errno: Optional[int] = None
        self._witness_log_dropped: int = 0

        self._state_write_status: str = EVENT_LOG_OK
        self._state_write_error: Optional[str] = None
        self._state_write_errno: Optional[int] = None
        self._state_write_dropped: int = 0

    def _record_samples_log_result(self, append_res: JsonlAppendResult) -> None:
        if append_res.ok:
            self._samples_log_status = EVENT_LOG_OK
            self._samples_log_error = None
            self._samples_log_errno = None
        else:
            self._samples_log_status = EVENT_LOG_DEGRADED
            self._samples_log_error = append_res.reason
            self._samples_log_errno = append_res.errno
            self._samples_log_dropped += 1

    def _record_witness_log_result(self, append_res: JsonlAppendResult) -> None:
        if append_res.ok:
            self._witness_log_status = EVENT_LOG_OK
            self._witness_log_error = None
            self._witness_log_errno = None
        else:
            self._witness_log_status = EVENT_LOG_DEGRADED
            self._witness_log_error = append_res.reason
            self._witness_log_errno = append_res.errno
            self._witness_log_dropped += 1

    def _record_state_write_ok(self) -> None:
        self._state_write_status = EVENT_LOG_OK
        self._state_write_error = None
        self._state_write_errno = None

    def _record_state_write_error(self, exc: Exception) -> None:
        self._state_write_status = EVENT_LOG_DEGRADED
        if isinstance(exc, OSError):
            if exc.errno == errno.ELOOP:
                self._state_write_error = EVENT_LOG_UNSAFE_SYMLINK
            elif exc.errno == errno.EINVAL:
                self._state_write_error = EVENT_LOG_NON_REGULAR
            else:
                self._state_write_error = f"{EVENT_LOG_IO_ERROR_PREFIX}{exc.errno}"
            self._state_write_errno = exc.errno
        else:
            self._state_write_error = EVENT_LOG_SERIALIZATION_ERROR
            self._state_write_errno = None
        self._state_write_dropped += 1

    def _samples_log_health(self) -> Dict[str, Any]:
        return {
            "status": self._samples_log_status,
            "reason": self._samples_log_error or EVENT_LOG_OK,
            "errno": self._samples_log_errno,
            "dropped_count": self._samples_log_dropped,
            "path": self.samples_writer.path,
        }

    def _witness_log_health(self) -> Dict[str, Any]:
        return {
            "status": self._witness_log_status,
            "reason": self._witness_log_error or EVENT_LOG_OK,
            "errno": self._witness_log_errno,
            "dropped_count": self._witness_log_dropped,
            "path": self.witness_writer.path,
        }

    def _state_write_health(self) -> Dict[str, Any]:
        return {
            "status": self._state_write_status,
            "reason": self._state_write_error or EVENT_LOG_OK,
            "errno": self._state_write_errno,
            "dropped_count": self._state_write_dropped,
            "path": str(self.state_file),
        }

    def request_stop(self, *_args: Any) -> None:
        self._stop_requested = True
        self._stop_event.set()

    def run(
        self,
        *,
        once: bool = False,
        max_cycles: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Run Stage B optical witness loop with opt-in and flock guards."""
        ts_start = time.time()

        # 1. Explicit opt-in gate (DECK_LAB_OPTICAL_PROBE=1)
        if not is_opt_in_enabled(self.env):
            return {
                "stage": "B",
                "ts": round(ts_start, 3),
                "status": STATUS_STANDBY,
                "reason": REASON_OPT_IN_REQUIRED,
                "opt_in_env": ENV_OPT_IN,
                "cycles": 0,
                "live_samples": 0,
                "duplicate_samples": 0,
                "standby_samples": 0,
                "witness_records": 0,
                "backend": self.backend_mode,
            }

        prev_sigterm = None
        prev_sigint = None
        signals_installed = False
        try:
            prev_sigterm = signal.signal(signal.SIGTERM, self.request_stop)
            prev_sigint = signal.signal(signal.SIGINT, self.request_stop)
            signals_installed = True
        except ValueError:
            # Running in non-main thread during unit tests
            signals_installed = False

        lock = LabInstanceLock(self.lock_file)
        lock_acquired = False
        backend: Optional[BaseOpticalBackend] = None
        try:
            # 2. Single-instance flock guard via LabInstanceLock
            lock_res = lock.try_acquire()
            if not lock_res.acquired:
                return {
                    "stage": "B",
                    "ts": round(ts_start, 3),
                    "status": STATUS_STANDBY,
                    "reason": lock_res.reason or REASON_LOCK_CONTENDED,
                    "lock_path": str(self.lock_file),
                    "owner_pid": lock_res.owner_pid,
                    "cycles": 0,
                    "live_samples": 0,
                    "duplicate_samples": 0,
                    "standby_samples": 0,
                    "witness_records": 0,
                    "backend": self.backend_mode,
                }
            lock_acquired = True

            backend = (
                self._injected_backend
                if self._injected_backend is not None
                else create_backend(
                    self.backend_mode,
                    device_path=self.device_path,
                    dev_root=self.dev_root,
                    bridge_dir=self.bridge_dir,
                    stale_sec=self.stale_sec,
                    max_future_skew_sec=self.max_future_skew_sec,
                )
            )
            tailer = WatchdogAlertTailer(self.watchdog_state_path)
            correlator = OpticalWitnessCorrelator(window_sec=self.window_sec)

            cycles = 0
            live_samples = 0
            duplicate_samples = 0
            standby_samples = 0
            witness_records = 0
            last_sample_dict: Optional[Dict[str, Any]] = None
            target_cycles = 1 if once else max_cycles
            self._reset_write_health()

            try:
                os.makedirs(self.runtime_dir, exist_ok=True)
            except OSError as exc:
                self._record_state_write_error(exc)

            while (
                not self._stop_requested
                and not self._stop_event.is_set()
                and (target_cycles is None or cycles < target_cycles)
            ):
                cycle_ts = time.time()
                sample = backend.read_sample(now=cycle_ts)
                sample_dict = sample.to_dict()
                last_sample_dict = sample_dict

                if sample.status == STATUS_LIVE and sample.is_duplicate:
                    duplicate_samples += 1
                else:
                    correlator.add_sample(sample_dict)
                    samples_res = self.samples_writer.try_append(sample_dict)
                    self._record_samples_log_result(samples_res)
                    if sample.status == STATUS_LIVE:
                        live_samples += 1
                    else:
                        standby_samples += 1

                new_alerts = tailer.poll_new_alerts()
                for alert in new_alerts:
                    record = correlator.correlate_alert(alert, now=cycle_ts)
                    witness_res = self.witness_writer.try_append(record)
                    self._record_witness_log_result(witness_res)
                    witness_records += 1

                cycles += 1
                state_snapshot = {
                    "stage": "B",
                    "ts": round(cycle_ts, 3),
                    "pid": os.getpid(),
                    "status": sample.status,
                    "reason": sample.reason,
                    "backend": sample.backend,
                    "cycles": cycles,
                    "live_samples": live_samples,
                    "duplicate_samples": duplicate_samples,
                    "standby_samples": standby_samples,
                    "witness_records": witness_records,
                    "watchdog_tailer_status": tailer.last_status,
                    "watchdog_state_path": self.watchdog_state_path,
                    "storage_bytes": (
                        self.samples_writer.total_bytes()
                        + self.witness_writer.total_bytes()
                    ),
                    "storage_cap_bytes": self.max_total_bytes,
                    "samples_log": self._samples_log_health(),
                    "witness_log": self._witness_log_health(),
                    "state_write": self._state_write_health(),
                    "last_sample": sample_dict,
                }
                try:
                    atomic_write_json(self.state_file, state_snapshot)
                except (OSError, ValueError, TypeError) as exc:
                    self._record_state_write_error(exc)
                else:
                    self._record_state_write_ok()

                if target_cycles is not None and cycles >= target_cycles:
                    break
                if not self._stop_requested and not self._stop_event.is_set():
                    self._stop_event.wait(self.interval_sec)

            final_status = (
                last_sample_dict["status"] if last_sample_dict else STATUS_STANDBY
            )
            final_reason = (
                last_sample_dict["reason"] if last_sample_dict else "STOPPED"
            )
            return {
                "stage": "B",
                "ts": round(time.time(), 3),
                "status": final_status,
                "reason": final_reason,
                "stopped_by_signal": self._stop_requested or self._stop_event.is_set(),
                "backend": (
                    last_sample_dict["backend"]
                    if last_sample_dict
                    else self.backend_mode
                ),
                "cycles": cycles,
                "live_samples": live_samples,
                "duplicate_samples": duplicate_samples,
                "standby_samples": standby_samples,
                "witness_records": witness_records,
                "storage_bytes": (
                    self.samples_writer.total_bytes()
                    + self.witness_writer.total_bytes()
                ),
                "storage_cap_bytes": self.max_total_bytes,
                "samples_log": self._samples_log_health(),
                "witness_log": self._witness_log_health(),
                "state_write": self._state_write_health(),
                "runtime_dir": str(self.runtime_dir),
            }
        finally:
            if backend is not None:
                try:
                    backend.close()
                except Exception:
                    pass
            if lock_acquired:
                lock.release()
            if signals_installed:
                try:
                    signal.signal(signal.SIGTERM, prev_sigterm)
                    signal.signal(signal.SIGINT, prev_sigint)
                except ValueError:
                    pass


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Stage B opt-in RF-correlated optical witness worker "
            f"(requires {ENV_OPT_IN}=1)."
        )
    )
    parser.add_argument(
        "--backend",
        choices=("auto", "v4l2", "camera2_bridge"),
        default="auto",
        help="Capture backend selection (default: auto).",
    )
    parser.add_argument(
        "--device",
        default=None,
        help="Explicit V4L2 device node (e.g. /dev/video0).",
    )
    parser.add_argument(
        "--dev-root",
        default="/dev",
        help="Devfs root for V4L2 auto-discovery (default: /dev).",
    )
    parser.add_argument(
        "--bridge-dir",
        default=None,
        help="Android Camera2 bind-mount bridge directory.",
    )
    parser.add_argument(
        "--stale-sec",
        type=argparse_positive_float,
        default=DEFAULT_BRIDGE_STALE_SEC,
        help="Maximum age in seconds for Camera2 bridge JSON (default: 30).",
    )
    parser.add_argument(
        "--max-future-skew-sec",
        type=argparse_non_negative_float,
        default=DEFAULT_BRIDGE_MAX_FUTURE_SKEW_SEC,
        help=(
            "Maximum allowed forward clock skew in seconds for Camera2 bridge JSON "
            f"(default: {DEFAULT_BRIDGE_MAX_FUTURE_SKEW_SEC:g})."
        ),
    )
    parser.add_argument(
        "--watchdog-state",
        default=DEFAULT_WATCHDOG_STATE,
        help=f"Read-only path to watchdog_state.json (default: {DEFAULT_WATCHDOG_STATE}).",
    )
    parser.add_argument(
        "--window-sec",
        type=argparse_positive_float,
        default=DEFAULT_CORRELATION_WINDOW_SEC,
        help="RF alert optical correlation window in seconds (default: 15).",
    )
    parser.add_argument(
        "--interval",
        type=argparse_positive_float,
        default=1.0,
        help="Sampling interval in seconds (default: 1.0).",
    )
    parser.add_argument(
        "--runtime-dir",
        default=None,
        help="Override runtime directory (default: /data/local/lab/optical_probe).",
    )
    parser.add_argument(
        "--lock-file",
        default=None,
        help="Override flock lockfile path.",
    )
    parser.add_argument(
        "--max-bytes",
        type=argparse_int(min_value=MIN_TOTAL_JSONL_BYTES, name="max_bytes"),
        default=DEFAULT_MAX_JSONL_BYTES,
        help=(
            f"Aggregate RotatingJsonlWriter byte cap "
            f"(default: {DEFAULT_MAX_JSONL_BYTES}, min: {MIN_TOTAL_JSONL_BYTES})."
        ),
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Execute a single capture + correlation cycle and exit.",
    )
    parser.add_argument(
        "--max-cycles",
        type=argparse_int(min_value=0, name="max_cycles"),
        default=None,
        help="Stop cleanly after N capture cycles.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print structured JSON summary to stdout.",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    worker = OpticalWitnessWorker(
        runtime_dir=Path(args.runtime_dir) if args.runtime_dir else None,
        lock_file=Path(args.lock_file) if args.lock_file else None,
        watchdog_state_path=args.watchdog_state,
        backend_mode=args.backend,
        device_path=args.device,
        dev_root=args.dev_root,
        bridge_dir=args.bridge_dir,
        stale_sec=args.stale_sec,
        max_future_skew_sec=args.max_future_skew_sec,
        window_sec=args.window_sec,
        interval_sec=args.interval,
        max_total_bytes=args.max_bytes,
    )
    summary = worker.run(once=args.once, max_cycles=args.max_cycles)
    if args.json:
        print(json.dumps(summary, indent=2, sort_keys=True, allow_nan=False))
    else:
        print(
            f"[optical_probe] stage=B status={summary['status']} "
            f"reason={summary['reason']} cycles={summary['cycles']} "
            f"live={summary['live_samples']} witness={summary['witness_records']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
