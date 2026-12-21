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
    STATE_STANDBY,
)
from deck.lab.rfmap.adapters import (
    DEFAULT_LTE_DIR,
    DEFAULT_LTE_STATE_FILE,
    DEFAULT_MAX_AGE_S,
    DEFAULT_MOTION_EVENTS_FILE,
    DEFAULT_MOTION_STATE_FILE,
    DEFAULT_PHY_DB_FILE,
    DEFAULT_PHY_JSONL_FILE,
    DEFAULT_RTL_DIR,
    DEFAULT_SENSOR_JSONL_FILE,
    DEFAULT_SENSOR_STATE_FILE,
    DEFAULT_WINDOW_S,
    motion_observations_to_live_snapshot,
    read_lte_phy_adapter,
    read_rtl_sdr_adapter,
    read_sensor_orientation_adapter,
    read_wifi_motion_observations,
    read_wifi_phy_metadata,
)
from deck.lab.rfmap.floorplan import FloorplanConfig
from deck.lab.rfmap.model import (
    DEFAULT_MAX_STALE_SEC,
    RoomCalibrationStore,
    RoomOccupancyScorer,
    ScorerConfig,
    is_valid_rssi,
    normalize_bssid,
)
from deck.lab.runtime import (
    LabInstanceLock,
    RotatingJsonlWriter,
    is_opt_in_enabled,
    load_json_opt,
    utc_iso,
    write_json_atomic,
)

DEFAULT_EVENTS_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB bounded cap
DEFAULT_EVENTS_BACKUPS = 1


def parse_live_snapshot(
    payload: Optional[Mapping[str, Any]],
) -> Tuple[Optional[Dict[str, Dict[str, Any]]], Optional[float]]:
    """Normalize a live RF snapshot JSON object into ``(observations, sample_ts)``.

    Accepts:
    - ``{"ts": float, "bssids": {"aa:bb:...": {"rssi_dbm": -55, "variance_dbm2": 1.2}}}``
    - ``{"ts": float, "bssids": {"aa:bb:...": -55.0}}``
    - ``{"ts": float, "ambient_bssids": [{"bssid": "...", "rssi_dbm": -55, "variance_dbm2": 0.5}]}``
    - ``{"ts": float, "bssid_vectors": [{"bssid": "...", "rssi_dbm": -55, "short_var": 0.5, "freq_mhz": 5180}]}``
    """
    if not isinstance(payload, Mapping):
        return None, None
    raw_ts = payload.get("sample_ts", payload.get("ts_epoch", payload.get("ts")))
    sample_ts: Optional[float] = None
    if raw_ts is not None:
        try:
            sample_ts = float(raw_ts)
        except (TypeError, ValueError):
            sample_ts = None

    observations: Dict[str, Dict[str, Any]] = {}
    if isinstance(payload.get("bssids"), Mapping):
        for raw_b, raw_v in payload["bssids"].items():
            bssid = normalize_bssid(raw_b)
            if not bssid:
                continue
            if isinstance(raw_v, Mapping):
                entry: Dict[str, Any] = {}
                rssi = raw_v.get("rssi_dbm", raw_v.get("rssi"))
                if is_valid_rssi(rssi):
                    entry["rssi_dbm"] = float(rssi)
                var = raw_v.get("variance_dbm2", raw_v.get("variance", raw_v.get("short_var")))
                if var is not None:
                    try:
                        entry["variance_dbm2"] = max(0.0, float(var))
                    except (TypeError, ValueError):
                        pass
                for opt_k in ("freq_mhz", "band", "channel_width", "width_mhz"):
                    if raw_v.get(opt_k) is not None:
                        entry[opt_k] = raw_v[opt_k]
                if entry:
                    observations[bssid] = entry
            elif is_valid_rssi(raw_v):
                observations[bssid] = {"rssi_dbm": float(raw_v), "variance_dbm2": 0.0}
    elif isinstance(payload.get("ambient_bssids"), Sequence) or isinstance(
        payload.get("bssid_vectors"), Sequence
    ):
        seq = (
            payload["ambient_bssids"]
            if isinstance(payload.get("ambient_bssids"), Sequence)
            else payload["bssid_vectors"]
        )
        for item in seq:
            if not isinstance(item, Mapping):
                continue
            bssid = normalize_bssid(item.get("bssid"))
            if not bssid:
                continue
            entry = {}
            rssi = item.get("rssi_dbm", item.get("rssi"))
            if is_valid_rssi(rssi):
                entry["rssi_dbm"] = float(rssi)
            var = item.get("variance_dbm2", item.get("variance", item.get("short_var")))
            if var is not None:
                try:
                    entry["variance_dbm2"] = max(0.0, float(var))
                except (TypeError, ValueError):
                    pass
            for opt_k in ("freq_mhz", "band", "channel_width", "width_mhz"):
                if item.get(opt_k) is not None:
                    entry[opt_k] = item[opt_k]
            if entry:
                observations[bssid] = entry

    return (observations or None), sample_ts


def _make_live_wifi_motion_sampler(
    *,
    motion_events_path: Optional[str] = DEFAULT_MOTION_EVENTS_FILE,
    motion_state_path: Optional[str] = DEFAULT_MOTION_STATE_FILE,
    phy_db_path: Optional[str] = DEFAULT_PHY_DB_FILE,
    phy_jsonl_path: Optional[str] = DEFAULT_PHY_JSONL_FILE,
    window_s: float = DEFAULT_WINDOW_S,
) -> Callable[
    [],
    Tuple[
        Optional[Dict[str, Dict[str, Any]]],
        Optional[float],
        Dict[str, Dict[str, Any]],
    ],
]:
    """Create a callable returning live ``wifi_motion_lab`` snapshots + PHY metadata."""

    def _sample() -> Tuple[
        Optional[Dict[str, Dict[str, Any]]],
        Optional[float],
        Dict[str, Dict[str, Any]],
    ]:
        observations, _reason = read_wifi_motion_observations(
            events_path=motion_events_path,
            state_path=motion_state_path,
            window_s=window_s,
        )
        phy_meta, _phy_status = read_wifi_phy_metadata(
            db_path=phy_db_path,
            jsonl_path=phy_jsonl_path,
        )
        obs, sample_ts = motion_observations_to_live_snapshot(
            observations, phy_metadata=phy_meta
        )
        return obs, sample_ts, phy_meta

    return _sample


def _make_live_wpa_sampler(
    sock_path: Optional[str] = None,
) -> Callable[[], Tuple[Optional[Dict[str, Dict[str, float]]], Optional[float]]]:
    """Create a callable returning live wpa_supplicant SCAN_RESULTS snapshots."""
    from deck.lab.wifi_motion_lab import WpaControlClient

    client = WpaControlClient(sock_path=sock_path)

    def _sample() -> Tuple[Optional[Dict[str, Dict[str, float]]], Optional[float]]:
        rows, err = client.query_scan_results()
        if err is not None or not rows:
            return None, None
        obs: Dict[str, Dict[str, float]] = {}
        for row in rows:
            bssid = normalize_bssid(row.get("bssid"))
            rssi = row.get("rssi_dbm")
            if bssid and is_valid_rssi(rssi):
                obs[bssid] = {"rssi_dbm": float(rssi), "variance_dbm2": 0.0}
        return (obs or None), time.time()

    return _sample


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

    def _build_scorer(self) -> RoomOccupancyScorer:
        cal = RoomCalibrationStore(self.calibration_path).load()
        return RoomOccupancyScorer(
            floorplan=self._explicit_floorplan,
            calibration=cal,
            config=self.scorer_config,
        )

    def read_baseline_orientation(self) -> Optional[Dict[str, Any]]:
        """Load optional ``baseline_orientation`` from ``room_calibration.json``."""
        cal = RoomCalibrationStore(self.calibration_path).load()
        if isinstance(cal, Mapping) and isinstance(
            cal.get("baseline_orientation"), Mapping
        ):
            return dict(cal["baseline_orientation"])
        return None

    def run_once(
        self,
        live_observations: Optional[Mapping[str, Mapping[str, Any]]],
        *,
        sample_ts: Optional[float],
        now: Optional[float] = None,
        phy_metadata: Optional[Mapping[str, Mapping[str, Any]]] = None,
        lte_adapter: Optional[Mapping[str, Any]] = None,
        rtl_adapter: Optional[Mapping[str, Any]] = None,
        sensor_adapter: Optional[Mapping[str, Any]] = None,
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
                    "reason": REASON_LOCK_CONTENDED,
                    "owner_pid": res.owner_pid,
                    "active_room": None,
                    "rooms": [],
                }
        try:
            scorer = self._build_scorer()
            result = scorer.score(
                live_observations,
                sample_ts=sample_ts,
                now=ts_now,
                phy_metadata=phy_metadata,
                lte_adapter=lte_adapter,
                rtl_adapter=rtl_adapter,
                sensor_adapter=sensor_adapter,
            )
            write_json_atomic(self.state_path, result, mode=0o640)

            state_changed = (
                result["overall_state"] != self._last_overall_state
                or result["active_room"] != self._last_active_room
            )
            if state_changed:
                self._events_writer.append(
                    {
                        "ts": result["ts"],
                        "ts_utc": result["ts_utc"],
                        "overall_state": result["overall_state"],
                        "reason": result["reason"],
                        "active_room": result["active_room"],
                        "perturbation_energy": result["perturbation_energy"],
                    }
                )
                self._last_overall_state = result["overall_state"]
                self._last_active_room = result["active_room"]
            return result
        finally:
            if lock is not None:
                lock.release()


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
        type=float,
        default=DEFAULT_MAX_STALE_SEC,
        help="Maximum allowed age (seconds) of RF observations before STANDBY.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Evaluate a single cycle and exit.",
    )
    parser.add_argument(
        "--interval-s",
        type=float,
        default=2.0,
        help="Polling interval in seconds for continuous mode.",
    )
    parser.add_argument(
        "--source",
        choices=("wifi_motion_lab", "wpa"),
        default="wifi_motion_lab",
        help="Live RF observation source (default: wifi_motion_lab; explicit fallback: wpa).",
    )
    parser.add_argument(
        "--motion-events",
        type=str,
        default=DEFAULT_MOTION_EVENTS_FILE,
        help="wifi_motion_lab JSONL events path.",
    )
    parser.add_argument(
        "--motion-state",
        type=str,
        default=DEFAULT_MOTION_STATE_FILE,
        help="wifi_motion_lab state JSON path.",
    )
    parser.add_argument(
        "--phy-db",
        type=str,
        default=DEFAULT_PHY_DB_FILE,
        help="wifi_phy_probe SQLite DB path (read-only).",
    )
    parser.add_argument(
        "--phy-jsonl",
        type=str,
        default=DEFAULT_PHY_JSONL_FILE,
        help="wifi_phy_probe JSONL path (read-only).",
    )
    parser.add_argument(
        "--lte-dir",
        type=str,
        default=DEFAULT_LTE_DIR,
        help="Optional lte_phy_tap JSONL directory.",
    )
    parser.add_argument(
        "--lte-state",
        type=str,
        default=DEFAULT_LTE_STATE_FILE,
        help="Optional lte_phy_tap state JSON path.",
    )
    parser.add_argument(
        "--rtl-dir",
        type=str,
        default=DEFAULT_RTL_DIR,
        help="Optional rtl_sdr lab directory.",
    )
    parser.add_argument(
        "--sensor-state",
        type=str,
        default=DEFAULT_SENSOR_STATE_FILE,
        help="Optional sensor_probe state JSON path.",
    )
    parser.add_argument(
        "--sensor-jsonl",
        type=str,
        default=DEFAULT_SENSOR_JSONL_FILE,
        help="Optional sensor_probe JSONL path.",
    )
    parser.add_argument(
        "--window-s",
        type=float,
        default=DEFAULT_WINDOW_S,
        help="Sliding window seconds for wifi_motion_lab observations.",
    )
    parser.add_argument(
        "--max-age-s",
        type=float,
        default=DEFAULT_MAX_AGE_S,
        help="Maximum allowed age (seconds) for optional radio/sensor adapters.",
    )
    parser.add_argument(
        "--wpa-sock",
        type=str,
        default=None,
        help="Optional wpa_supplicant control socket path for --source wpa fallback.",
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

    def _read_optional_adapters() -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
        lte_ad = read_lte_phy_adapter(
            lte_dir=args.lte_dir,
            state_file=args.lte_state,
            max_age_s=args.max_age_s,
        )
        rtl_ad = read_rtl_sdr_adapter(
            rtl_dir=args.rtl_dir,
            max_age_s=args.max_age_s,
        )
        sensor_ad = read_sensor_orientation_adapter(
            state_file=args.sensor_state,
            jsonl_file=args.sensor_jsonl,
            baseline_orientation=worker.read_baseline_orientation(),
            max_age_s=args.max_age_s,
        )
        return lte_ad, rtl_ad, sensor_ad

    if args.input_file is not None:
        raw = load_json_opt(args.input_file)
        obs, sample_ts = parse_live_snapshot(raw)
        phy_meta, _ = read_wifi_phy_metadata(
            db_path=args.phy_db, jsonl_path=args.phy_jsonl
        )
        lte_ad, rtl_ad, sensor_ad = _read_optional_adapters()
        result = worker.run_once(
            obs,
            sample_ts=sample_ts,
            phy_metadata=phy_meta,
            lte_adapter=lte_ad,
            rtl_adapter=rtl_ad,
            sensor_adapter=sensor_ad,
        )
        if args.json:
            print(json.dumps(result, indent=2, sort_keys=True))
        else:
            print(
                f"[RFMAP WORKER] state={result['overall_state']} "
                f"active_room={result['active_room']} reason={result['reason']}"
            )
        return 0

    if args.source == "wpa":
        wpa_sampler = _make_live_wpa_sampler(sock_path=args.wpa_sock)

        def _poll_live() -> Tuple[
            Optional[Dict[str, Dict[str, Any]]],
            Optional[float],
            Dict[str, Dict[str, Any]],
        ]:
            obs, sample_ts = wpa_sampler()
            phy_meta, _ = read_wifi_phy_metadata(
                db_path=args.phy_db, jsonl_path=args.phy_jsonl
            )
            return obs, sample_ts, phy_meta

    else:
        _poll_live = _make_live_wifi_motion_sampler(
            motion_events_path=args.motion_events,
            motion_state_path=args.motion_state,
            phy_db_path=args.phy_db,
            phy_jsonl_path=args.phy_jsonl,
            window_s=args.window_s,
        )

    if args.once:
        obs, sample_ts, phy_meta = _poll_live()
        lte_ad, rtl_ad, sensor_ad = _read_optional_adapters()
        result = worker.run_once(
            obs,
            sample_ts=sample_ts,
            phy_metadata=phy_meta,
            lte_adapter=lte_ad,
            rtl_adapter=rtl_ad,
            sensor_adapter=sensor_ad,
        )
        if args.json:
            print(json.dumps(result, indent=2, sort_keys=True))
        else:
            print(
                f"[RFMAP WORKER] state={result['overall_state']} "
                f"active_room={result['active_room']} reason={result['reason']}"
            )
        return 0

    lock = LabInstanceLock(worker.lock_path)
    lock_res = lock.try_acquire()
    if not lock_res.acquired:
        standby = {
            "ts": round(time.time(), 3),
            "ts_utc": utc_iso(),
            "overall_state": STATE_STANDBY,
            "reason": REASON_LOCK_CONTENDED,
            "owner_pid": lock_res.owner_pid,
            "active_room": None,
            "rooms": [],
        }
        if args.json:
            print(json.dumps(standby, indent=2, sort_keys=True))
        else:
            print(f"[RFMAP WORKER] STANDBY ({REASON_LOCK_CONTENDED})")
        return 0

    try:
        while True:
            obs, sample_ts, phy_meta = _poll_live()
            lte_ad, rtl_ad, sensor_ad = _read_optional_adapters()
            worker.run_once(
                obs,
                sample_ts=sample_ts,
                phy_metadata=phy_meta,
                lte_adapter=lte_ad,
                rtl_adapter=rtl_ad,
                sensor_adapter=sensor_ad,
                acquire_lock=False,
            )
            time.sleep(max(0.2, float(args.interval_s)))
    except KeyboardInterrupt:
        return 0
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
