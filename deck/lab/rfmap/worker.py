#!/usr/bin/env python3
"""Isolated stationary 3D room occupancy inference worker.

Scores live per-BSSID RF multipath perturbations against
``room_calibration.json`` and writes atomic JSON to
``/data/local/lab/rfmap/occupancy_state.json`` ready for a read-only floorplan
overlay after Gate 4 graduation, plus size-bounded transition events to
``occupancy_events.jsonl``.

Guardrails:
- Strict ZERO-MOCK: Uncalibrated rooms emit ``STANDBY`` (``UNCALIBRATED``);
  missing or stale RF inputs emit ``STANDBY`` (``NO_RF_INPUT`` /
  ``STALE_RF_INPUT``); never synthesizes occupancy.
- OFFLINE-FIRST: Python 3 standard library only; zero network calls.
- SELF-HEALING: Uses ``LabInstanceLock`` (single-instance ``flock`` via
  ``deck/lab/runtime.py``) and ``RotatingJsonlWriter`` for bounded flash usage.
- ISOLATED: Never writes to ``rf.db``, ``deck_server.py``, or ``amap_es56.js``.
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.rfmap import (
    DEFAULT_OUT_DIR,
    ENV_OPT_IN,
    REASON_LOCK_CONTENDED,
    REASON_NO_RF_INPUT,
    REASON_OPT_IN_DISABLED,
    REASON_UNCALIBRATED,
    STATE_STANDBY,
)
from deck.lab.rfmap.floorplan import FloorplanConfig
from deck.lab.rfmap.live_wpa import (
    DEFAULT_MIN_SCAN_INTERVAL_S,
    DEFAULT_ONCE_INTERVAL_S,
    DEFAULT_ONCE_SAMPLES,
    DEFAULT_SCAN_SETTLE_S,
    DEFAULT_WINDOW_MAX_AGE_S,
    DEFAULT_WINDOW_MAX_SAMPLES,
    LiveWpaSampler,
)
from deck.lab.rfmap.model import (
    DEFAULT_MAX_STALE_SEC,
    RoomCalibrationStore,
    RoomOccupancyScorer,
    ScorerConfig,
    is_valid_rssi,
    is_valid_variance,
    normalize_bssid,
    parse_finite_timestamp,
)
from deck.lab.runtime import (
    EVENT_LOG_DEGRADED,
    EVENT_LOG_OK,
    JsonlAppendResult,
    LabInstanceLock,
    RotatingJsonlWriter,
    is_opt_in_enabled,
    load_json_opt,
    utc_iso,
    write_json_atomic,
)

try:
    from deck.lab.validation import (
        argparse_non_negative_float,
        argparse_positive_float,
        require_int,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = Path(__file__).resolve().parent.parent
    if str(_lab_dir) not in sys.path:
        sys.path.append(str(_lab_dir))
    from validation import (  # type: ignore
        argparse_non_negative_float,
        argparse_positive_float,
        require_int,
    )

DEFAULT_EVENTS_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB bounded cap
DEFAULT_EVENTS_BACKUPS = 1


class _WorkerShutdown(BaseException):
    """Internal exception raised by termination signal handlers for clean teardown."""


def parse_live_snapshot(
    payload: Optional[Mapping[str, Any]],
) -> Tuple[Optional[Dict[str, Dict[str, float]]], Optional[float]]:
    """Normalize a live RF snapshot JSON object into ``(observations, sample_ts)``.

    Accepts:
    - ``{"ts": float, "bssids": {"aa:bb:...": {"rssi_dbm": -55, "variance_dbm2": 1.2}}}``
    - ``{"ts": float, "bssids": {"aa:bb:...": -55.0}}``
    - ``{"ts": float, "ambient_bssids": [{"bssid": "...", "rssi_dbm": -55, "variance_dbm2": 0.5}]}``
    """
    if not isinstance(payload, Mapping):
        return None, None
    raw_ts = payload.get("sample_ts", payload.get("ts"))
    sample_ts = parse_finite_timestamp(raw_ts)

    observations: Dict[str, Dict[str, float]] = {}
    if isinstance(payload.get("bssids"), Mapping):
        for raw_b, raw_v in payload["bssids"].items():
            bssid = normalize_bssid(raw_b)
            if not bssid:
                continue
            if isinstance(raw_v, Mapping):
                entry: Dict[str, float] = {}
                rssi = raw_v.get("rssi_dbm", raw_v.get("rssi"))
                if is_valid_rssi(rssi):
                    entry["rssi_dbm"] = float(rssi)
                var = raw_v.get("variance_dbm2", raw_v.get("variance"))
                if is_valid_variance(var):
                    entry["variance_dbm2"] = float(var)
                if entry:
                    observations[bssid] = entry
            elif is_valid_rssi(raw_v):
                observations[bssid] = {"rssi_dbm": float(raw_v), "variance_dbm2": 0.0}
    elif isinstance(payload.get("ambient_bssids"), Sequence):
        for item in payload["ambient_bssids"]:
            if not isinstance(item, Mapping):
                continue
            bssid = normalize_bssid(item.get("bssid"))
            if not bssid:
                continue
            entry = {}
            rssi = item.get("rssi_dbm", item.get("rssi"))
            if is_valid_rssi(rssi):
                entry["rssi_dbm"] = float(rssi)
            var = item.get("variance_dbm2", item.get("variance"))
            if is_valid_variance(var):
                entry["variance_dbm2"] = float(var)
            if entry:
                observations[bssid] = entry

    return (observations or None), sample_ts


def _make_live_wpa_sampler(
    sock_path: Optional[str] = None,
    *,
    min_scan_interval_s: float = DEFAULT_MIN_SCAN_INTERVAL_S,
    scan_settle_s: float = DEFAULT_SCAN_SETTLE_S,
    window_max_samples: int = DEFAULT_WINDOW_MAX_SAMPLES,
    window_max_age_s: float = DEFAULT_WINDOW_MAX_AGE_S,
    wpa_client: Optional[Any] = None,
) -> LiveWpaSampler:
    """Create a context-managed live wpa_supplicant SCAN_RESULTS sampler."""
    return LiveWpaSampler(
        sock_path=sock_path,
        min_scan_interval_s=min_scan_interval_s,
        scan_settle_s=scan_settle_s,
        window_max_samples=window_max_samples,
        window_max_age_s=window_max_age_s,
        client=wpa_client,
    )


class RfmapInferenceWorker:
    """Stationary 3D room occupancy worker with flock guard and atomic JSON output."""

    def __init__(
        self,
        *,
        out_dir: Path = DEFAULT_OUT_DIR,
        calibration_path: Optional[Path] = None,
        state_path: Optional[Path] = None,
        events_path: Optional[Path] = None,
        lock_path: Optional[Path] = None,
        floorplan: Optional[FloorplanConfig] = None,
        scorer_config: Optional[ScorerConfig] = None,
        events_max_bytes: int = DEFAULT_EVENTS_MAX_BYTES,
        events_backups: int = DEFAULT_EVENTS_BACKUPS,
    ) -> None:
        self.out_dir = Path(out_dir)
        self.calibration_path = (
            Path(calibration_path)
            if calibration_path is not None
            else self.out_dir / "room_calibration.json"
        )
        self.state_path = (
            Path(state_path)
            if state_path is not None
            else self.out_dir / "occupancy_state.json"
        )
        self.events_path = (
            Path(events_path)
            if events_path is not None
            else self.out_dir / "occupancy_events.jsonl"
        )
        self.lock_path = (
            Path(lock_path)
            if lock_path is not None
            else self.out_dir / "rfmap.lock"
        )
        self.scorer_config = scorer_config or ScorerConfig()
        self._explicit_floorplan = floorplan
        self._events_writer = RotatingJsonlWriter(
            self.events_path,
            max_total_bytes=events_max_bytes,
            backup_count=events_backups,
        )
        self._last_active_room: Optional[str] = None
        self._last_overall_state: Optional[str] = None
        self._last_reason: Optional[str] = None
        self._event_log_status: str = EVENT_LOG_OK
        self._event_log_error: Optional[str] = None
        self._event_log_errno: Optional[int] = None
        self._event_log_dropped: int = 0

    def _record_event_log_result(self, append_res: JsonlAppendResult) -> None:
        if append_res.ok:
            self._event_log_status = EVENT_LOG_OK
            self._event_log_error = None
            self._event_log_errno = None
        else:
            self._event_log_status = EVENT_LOG_DEGRADED
            self._event_log_error = append_res.reason
            self._event_log_errno = append_res.errno
            self._event_log_dropped += 1

    def _event_log_health(self) -> Dict[str, Any]:
        return {
            "status": self._event_log_status,
            "reason": self._event_log_error or EVENT_LOG_OK,
            "errno": self._event_log_errno,
            "dropped_count": self._event_log_dropped,
            "path": self._events_writer.path,
        }

    def _build_scorer(self) -> RoomOccupancyScorer:
        cal = RoomCalibrationStore(self.calibration_path).load()
        return RoomOccupancyScorer(
            floorplan=self._explicit_floorplan,
            calibration=cal,
            config=self.scorer_config,
        )

    def _standby_uncalibrated_result(
        self,
        *,
        sample_ts: Optional[float],
        now: float,
    ) -> Dict[str, Any]:
        fp = self._explicit_floorplan or FloorplanConfig.default()
        scorer = RoomOccupancyScorer(
            floorplan=fp,
            calibration=None,
            config=self.scorer_config,
        )
        safe_sample_ts = parse_finite_timestamp(sample_ts)
        rooms_out = [
            scorer._standby_room_entry(r.room_id, REASON_UNCALIBRATED)
            for r in fp.rooms
        ]
        return scorer._wrap_result(
            overall_state=STATE_STANDBY,
            reason=REASON_UNCALIBRATED,
            sample_ts=safe_sample_ts,
            now=now,
            rooms_out=rooms_out,
            active_room=None,
            perturbation_energy=None,
        )

    def run_once(
        self,
        live_observations: Optional[Mapping[str, Mapping[str, Any]]],
        *,
        sample_ts: Optional[float],
        now: Optional[float] = None,
        acquire_lock: bool = True,
    ) -> Dict[str, Any]:
        """Score one observation snapshot and atomically write ``occupancy_state.json``."""
        ts_now = time.time() if now is None else float(now)
        lock: Optional[LabInstanceLock] = None
        if acquire_lock:
            lock = LabInstanceLock(self.lock_path)
            res = lock.try_acquire()
            if not res.acquired:
                return {
                    "ts": round(ts_now, 3),
                    "ts_utc": utc_iso(ts_now),
                    "overall_state": STATE_STANDBY,
                    "reason": res.reason or REASON_LOCK_CONTENDED,
                    "owner_pid": res.owner_pid,
                    "active_room": None,
                    "rooms": [],
                }
        try:
            try:
                scorer = self._build_scorer()
                result = scorer.score(
                    live_observations,
                    sample_ts=sample_ts,
                    now=ts_now,
                )
            except (ValueError, TypeError, KeyError, ZeroDivisionError):
                result = self._standby_uncalibrated_result(
                    sample_ts=sample_ts,
                    now=ts_now,
                )
            state_changed = (
                result["overall_state"] != self._last_overall_state
                or result["active_room"] != self._last_active_room
                or result["reason"] != self._last_reason
            )
            if state_changed:
                append_res = self._events_writer.try_append(
                    {
                        "ts": result["ts"],
                        "ts_utc": result["ts_utc"],
                        "overall_state": result["overall_state"],
                        "reason": result["reason"],
                        "active_room": result["active_room"],
                        "perturbation_energy": result["perturbation_energy"],
                    }
                )
                self._record_event_log_result(append_res)
                if append_res.ok:
                    self._last_overall_state = result["overall_state"]
                    self._last_active_room = result["active_room"]
                    self._last_reason = result["reason"]

            result["event_log"] = self._event_log_health()
            write_json_atomic(self.state_path, result, mode=0o640)
            return result
        finally:
            if lock is not None:
                lock.release()


def _argparse_bounded_int(*, min_value: int, name: str) -> Callable[[str], int]:
    """Return an argparse ``type=`` converter enforcing integer >= ``min_value``."""

    def _convert(raw: str) -> int:
        try:
            return require_int(raw, name, min_value=min_value, clamp=False)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from exc

    return _convert


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Stationary 3D room occupancy inference worker."
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Lab output directory for calibration, state JSON, events, and lock.",
    )
    parser.add_argument(
        "--input-file",
        type=Path,
        default=None,
        help="Offline JSON snapshot file with live per-BSSID observations.",
    )
    parser.add_argument(
        "--max-stale-sec",
        type=argparse_positive_float,
        default=DEFAULT_MAX_STALE_SEC,
        help="Maximum allowed age (seconds) of RF observations before STANDBY.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Evaluate a single cycle and exit.",
    )
    parser.add_argument(
        "--once-samples",
        type=_argparse_bounded_int(min_value=1, name="once-samples"),
        default=DEFAULT_ONCE_SAMPLES,
        help="Number of live scan samples to collect in a --once burst.",
    )
    parser.add_argument(
        "--once-interval-s",
        type=argparse_non_negative_float,
        default=DEFAULT_ONCE_INTERVAL_S,
        help="Delay in seconds between live scan samples in a --once burst.",
    )
    parser.add_argument(
        "--interval-s",
        type=argparse_positive_float,
        default=2.0,
        help="Polling interval in seconds for continuous mode.",
    )
    parser.add_argument(
        "--min-scan-interval-s",
        type=argparse_non_negative_float,
        default=DEFAULT_MIN_SCAN_INTERVAL_S,
        help="Minimum interval in seconds between active SCAN commands.",
    )
    parser.add_argument(
        "--scan-settle-s",
        type=argparse_non_negative_float,
        default=DEFAULT_SCAN_SETTLE_S,
        help="Delay in seconds to wait for an active SCAN to settle before reading SCAN_RESULTS.",
    )
    parser.add_argument(
        "--window-samples",
        type=_argparse_bounded_int(min_value=1, name="window-samples"),
        default=DEFAULT_WINDOW_MAX_SAMPLES,
        help="Maximum samples retained per BSSID in the live RSSI sliding window.",
    )
    parser.add_argument(
        "--window-age-s",
        type=argparse_positive_float,
        default=DEFAULT_WINDOW_MAX_AGE_S,
        help="Maximum age in seconds for samples retained in the live RSSI sliding window.",
    )
    parser.add_argument(
        "--wpa-sock",
        type=str,
        default=None,
        help="Optional wpa_supplicant control socket path for live polling.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    # Require explicit DECK_LAB_RFMAP=1 for live daemon mode (offline --input-file allowed)
    if args.input_file is None and not is_opt_in_enabled(ENV_OPT_IN):
        standby = {
            "ts": round(time.time(), 3),
            "ts_utc": utc_iso(),
            "overall_state": STATE_STANDBY,
            "reason": REASON_OPT_IN_DISABLED,
            "hint": f"Set {ENV_OPT_IN}=1 for live polling or pass --input-file",
            "active_room": None,
            "rooms": [],
        }
        if args.json:
            print(json.dumps(standby, indent=2, sort_keys=True))
        else:
            print(f"[RFMAP WORKER] STANDBY ({REASON_OPT_IN_DISABLED})")
        return 0

    worker = RfmapInferenceWorker(
        out_dir=args.out_dir,
        scorer_config=ScorerConfig(max_stale_sec=args.max_stale_sec),
    )

    if args.input_file is not None:
        raw = load_json_opt(args.input_file)
        obs, sample_ts = parse_live_snapshot(raw)
        result = worker.run_once(obs, sample_ts=sample_ts)
        if args.json:
            print(json.dumps(result, indent=2, sort_keys=True))
        else:
            print(
                f"[RFMAP WORKER] state={result['overall_state']} "
                f"active_room={result['active_room']} reason={result['reason']}"
            )
        return 0

    def _handle_termination_signal(signum: int, _frame: Any) -> None:
        raise _WorkerShutdown(signum)

    previous_handlers: Dict[int, Any] = {}
    candidate_signals = [signal.SIGTERM]
    sighup = getattr(signal, "SIGHUP", None)
    if sighup is not None:
        candidate_signals.append(sighup)

    for sig in candidate_signals:
        try:
            prev_handler = signal.getsignal(sig)
            signal.signal(sig, _handle_termination_signal)
        except ValueError:
            break
        previous_handlers[sig] = prev_handler

    try:
        try:
            lock = LabInstanceLock(worker.lock_path)
            lock_res = lock.try_acquire()
            if not lock_res.acquired:
                reason = lock_res.reason or REASON_LOCK_CONTENDED
                standby = {
                    "ts": round(time.time(), 3),
                    "ts_utc": utc_iso(),
                    "overall_state": STATE_STANDBY,
                    "reason": reason,
                    "owner_pid": lock_res.owner_pid,
                    "active_room": None,
                    "rooms": [],
                }
                if args.json:
                    print(json.dumps(standby, indent=2, sort_keys=True))
                else:
                    print(f"[RFMAP WORKER] STANDBY ({reason})")
                return 0

            try:
                with _make_live_wpa_sampler(
                    sock_path=args.wpa_sock,
                    min_scan_interval_s=args.min_scan_interval_s,
                    scan_settle_s=args.scan_settle_s,
                    window_max_samples=args.window_samples,
                    window_max_age_s=args.window_age_s,
                ) as sampler:
                    if args.once:
                        obs, sample_ts = sampler.sample_burst(
                            samples=args.once_samples,
                            interval_s=args.once_interval_s,
                        )
                        result = worker.run_once(
                            obs, sample_ts=sample_ts, acquire_lock=False
                        )
                        if args.json:
                            print(json.dumps(result, indent=2, sort_keys=True))
                        else:
                            print(
                                f"[RFMAP WORKER] state={result['overall_state']} "
                                f"active_room={result['active_room']} reason={result['reason']}"
                            )
                        return 0

                    while True:
                        obs, sample_ts = sampler()
                        worker.run_once(obs, sample_ts=sample_ts, acquire_lock=False)
                        time.sleep(max(0.2, float(args.interval_s)))
            finally:
                lock.release()
        except (KeyboardInterrupt, _WorkerShutdown):
            return 0
    finally:
        for sig, prev_handler in previous_handlers.items():
            try:
                signal.signal(sig, prev_handler)
            except ValueError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
