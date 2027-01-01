#!/usr/bin/env python3
"""Offline CLI calibration helper for stationary 3D RF room occupancy.

Records real measured per-BSSID RSSI mean and variance profiles for:
- ``--mode quiet``: Empty/quiet apartment baseline.
- ``--mode room --room-id <id>``: Per-room walk-through perturbation profile.

Persists atomically to ``/data/local/lab/rfmap/room_calibration.json`` (or
``--out-dir`` / ``DECK_LAB_RUNTIME_ROOT/rfmap/room_calibration.json``).

Guardrails:
- Strict ZERO-MOCK: Only records measured samples from ``--input-file`` or
  live ``wpa_supplicant`` ``SCAN_RESULTS``; never fabricates RSSI values.
- OFFLINE-FIRST: Python 3 standard library only; zero network calls.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.rfmap import (
    DEFAULT_OUT_DIR,
    REASON_LOCK_CONTENDED,
    STATE_STANDBY,
)
from deck.lab.rfmap.floorplan import (
    APAnchor,
    DEFAULT_CEILING_Z_M,
    FloorplanConfig,
    Point3D,
    ROOM_IDS,
)
from deck.lab.rfmap.live_wpa import (
    DEFAULT_MIN_SCAN_INTERVAL_S,
    DEFAULT_SCAN_SETTLE_S,
    FATAL_WPA_ERRORS,
)
from deck.lab.wifi_motion_lab import (
    DEFAULT_SCAN_INTERVAL_S,
    RssiSampler,
    WpaSignalClient,
)
from deck.lab.rfmap.model import (
    DEFAULT_MIN_CALIBRATION_SAMPLES,
    GEOMETRY_TOL_M,
    RoomCalibrationStore,
    build_quiet_baseline,
    build_room_profile,
    is_room_calibrated,
    new_baseline_epoch,
    recompute_bssid_profile,
)
from deck.lab.runtime import (
    DEFAULT_MAX_JSONL_READ_BYTES,
    FILE_READ_OK,
    LabInstanceLock,
    load_jsonl,
    read_regular_file_text_with_status,
    utc_iso,
)

try:
    from deck.lab.validation import (
        argparse_non_negative_float,
        argparse_positive_float,
        require_finite_float,
        require_int,
        require_non_negative_float,
        require_positive_float,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = Path(__file__).resolve().parent.parent
    if str(_lab_dir) not in sys.path:
        sys.path.append(str(_lab_dir))
    from validation import (  # type: ignore
        argparse_non_negative_float,
        argparse_positive_float,
        require_finite_float,
        require_int,
        require_non_negative_float,
        require_positive_float,
    )


def parse_xyz(raw: str) -> Tuple[float, float, float]:
    """Parse ``x,y,z`` coordinate string in meters."""
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 3:
        raise ValueError(f"Expected x,y,z coordinates, got: {raw!r}")
    return (
        require_finite_float(parts[0], "x"),
        require_finite_float(parts[1], "y"),
        require_finite_float(parts[2], "z"),
    )


def parse_ap_anchor_spec(spec: str) -> APAnchor:
    """Parse ``bssid=x,y,z[,freq_mhz[,label]]`` into an ``APAnchor``."""
    if "=" not in spec:
        raise ValueError(f"Expected bssid=x,y,z[,freq_mhz], got: {spec!r}")
    bssid, rest = spec.split("=", 1)
    parts = [p.strip() for p in rest.split(",")]
    if len(parts) < 3:
        raise ValueError(f"Expected at least x,y,z for AP anchor {bssid!r}")
    x = require_finite_float(parts[0], "x")
    y = require_finite_float(parts[1], "y")
    z = require_finite_float(parts[2], "z")
    freq_mhz = (
        require_positive_float(parts[3], "freq_mhz")
        if len(parts) >= 4 and parts[3]
        else 2437.0
    )
    label = parts[4] if len(parts) >= 5 else ""
    return APAnchor(
        bssid=bssid.strip().lower(),
        position=Point3D(x=x, y=y, z=z),
        freq_mhz=freq_mhz,
        label=label,
    )


def _reject_json_constant(token: str) -> Any:
    """Reject non-standard RFC 8259 JSON constants (NaN, Infinity, -Infinity)."""
    raise ValueError(f"non-standard JSON constant not allowed: {token}")


def load_frames_from_file(path: Path) -> List[Dict[str, Any]]:
    """Load calibration frames from a JSON array/object or JSONL capture file."""
    p = Path(path)
    if p.suffix.lower() == ".jsonl":
        return load_jsonl(p, skip_invalid=True)
    text_res = read_regular_file_text_with_status(
        p,
        max_bytes=DEFAULT_MAX_JSONL_READ_BYTES,
        encoding="utf-8",
        errors="strict",
    )
    if text_res.status != FILE_READ_OK or text_res.text is None:
        return []
    text = text_res.text.strip()
    if not text:
        return []
    try:
        parsed = json.loads(text, parse_constant=_reject_json_constant)
    except json.JSONDecodeError:
        return load_jsonl(p, skip_invalid=True)
    except ValueError:
        return []
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    if isinstance(parsed, dict):
        if isinstance(parsed.get("frames"), list):
            return [item for item in parsed["frames"] if isinstance(item, dict)]
        return [parsed]
    return []


def collect_live_wpa_frames(
    *,
    samples: int,
    interval_s: float,
    sock_path: Optional[str] = None,
    min_scan_interval_s: float = DEFAULT_MIN_SCAN_INTERVAL_S,
    scan_settle_s: float = DEFAULT_SCAN_SETTLE_S,
    wpa_client: Optional[Any] = None,
    monotonic_fn: Callable[[], float] = time.monotonic,
    time_fn: Callable[[], float] = time.time,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> List[Dict[str, Any]]:
    """Collect measured multi-BSSID frames from wpa_supplicant SCAN_RESULTS."""
    count = require_int(samples, "samples", min_value=1)
    delay = require_non_negative_float(interval_s, "interval_s")
    min_scan_interval = require_non_negative_float(
        min_scan_interval_s, "min_scan_interval_s"
    )
    scan_settle = require_non_negative_float(scan_settle_s, "scan_settle_s")
    frames: List[Dict[str, Any]] = []
    client = (
        wpa_client if wpa_client is not None else WpaSignalClient(sock_path=sock_path)
    )
    with RssiSampler(
        wpa_client=client,
        scan_interval_s=(
            min_scan_interval if min_scan_interval > 0.0 else DEFAULT_SCAN_INTERVAL_S
        ),
        monotonic_fn=monotonic_fn,
    ) as sampler:
        if min_scan_interval > 0.0:
            delay = max(delay, min_scan_interval)
        for idx in range(count):
            reading, err = sampler.sample_multi_bssid(
                min_scan_interval_s=min_scan_interval,
                scan_settle_s=scan_settle,
                sleep_fn=sleep_fn,
                allow_cached=False,
                fail_on_scan_error=True,
                update_rolling_stats=False,
            )
            if err in FATAL_WPA_ERRORS:
                break
            rows = (
                reading.get("ambient_bssids")
                if err is None and isinstance(reading, dict)
                else None
            )
            if rows:
                frames.append(
                    {
                        "ts": float(time_fn()),
                        "ambient_bssids": rows,
                    }
                )
            if idx + 1 < count and delay > 0.0:
                sleep_fn(delay)
    return frames


def _lock_standby_result(
    *,
    lock_res: Any,
    lock_path: Path,
    mode: str,
    calibration_path: Path,
    room_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a STANDBY payload when calibration lock acquisition fails."""
    result: Dict[str, Any] = {
        "status": STATE_STANDBY,
        "reason": lock_res.reason or REASON_LOCK_CONTENDED,
        "owner_pid": lock_res.owner_pid,
        "lock_path": str(lock_path),
        "mode": mode,
        "calibration_path": str(calibration_path),
    }
    if mode == "room" and room_id is not None:
        result["room_id"] = room_id
    return result


def _floorplan_geometry_changed(
    prior_fp: FloorplanConfig,
    new_fp: FloorplanConfig,
) -> bool:
    """Return True if tablet_anchor or ceiling_z_m changed beyond GEOMETRY_TOL_M."""
    return not (
        math.isclose(
            prior_fp.tablet_anchor.x,
            new_fp.tablet_anchor.x,
            rel_tol=0.0,
            abs_tol=GEOMETRY_TOL_M,
        )
        and math.isclose(
            prior_fp.tablet_anchor.y,
            new_fp.tablet_anchor.y,
            rel_tol=0.0,
            abs_tol=GEOMETRY_TOL_M,
        )
        and math.isclose(
            prior_fp.tablet_anchor.z,
            new_fp.tablet_anchor.z,
            rel_tol=0.0,
            abs_tol=GEOMETRY_TOL_M,
        )
        and math.isclose(
            prior_fp.ceiling_z_m,
            new_fp.ceiling_z_m,
            rel_tol=0.0,
            abs_tol=GEOMETRY_TOL_M,
        )
    )


def run_calibration(
    *,
    mode: str,
    calibration_path: Path,
    frames: Sequence[Mapping[str, Any]],
    room_id: Optional[str] = None,
    ceiling_z_m: Optional[float] = None,
    tablet_anchor: Optional[Tuple[float, float, float]] = None,
    ap_anchors: Optional[Sequence[APAnchor]] = None,
    min_samples: int = DEFAULT_MIN_CALIBRATION_SAMPLES,
    acquire_lock: bool = True,
    lock_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Update and atomically save ``room_calibration.json`` from measured frames."""
    min_samples = require_int(
        min_samples,
        "min_samples",
        min_value=DEFAULT_MIN_CALIBRATION_SAMPLES,
    )
    if ceiling_z_m is not None:
        ceiling_z_m = require_positive_float(ceiling_z_m, "ceiling_z_m")
    if mode not in ("quiet", "room"):
        raise ValueError(f"Unsupported calibration mode: {mode!r}")
    if mode == "room" and (not room_id or room_id not in ROOM_IDS):
        raise ValueError(
            f"Invalid room_id {room_id!r}; expected one of {ROOM_IDS}"
        )

    store = RoomCalibrationStore(calibration_path, lock_path=lock_path)
    lock: Optional[LabInstanceLock] = None
    if acquire_lock:
        lock = LabInstanceLock(store.lock_path)
        lock_res = lock.try_acquire()
        if not lock_res.acquired:
            return _lock_standby_result(
                lock_res=lock_res,
                lock_path=store.lock_path,
                mode=mode,
                calibration_path=calibration_path,
                room_id=room_id,
            )

    try:
        existing = store.load()

        if existing is not None and isinstance(existing.get("floorplan"), Mapping):
            prior_fp = FloorplanConfig.from_dict(existing["floorplan"])
        else:
            prior_fp = FloorplanConfig.default()

        # Apply explicit geometry overrides if supplied
        eff_z = float(ceiling_z_m) if ceiling_z_m is not None else prior_fp.ceiling_z_m
        eff_tablet = (
            tablet_anchor
            if tablet_anchor is not None
            else (
                prior_fp.tablet_anchor.x,
                prior_fp.tablet_anchor.y,
                prior_fp.tablet_anchor.z,
            )
        )
        merged_aps = dict(prior_fp.ap_anchors)
        for ap in ap_anchors or ():
            merged_aps[ap.bssid] = ap

        fp = FloorplanConfig.default(
            ceiling_z_m=eff_z,
            units_per_meter=prior_fp.units_per_meter,
            tablet_anchor=eff_tablet,
            ap_anchors=merged_aps,
        )
        geometry_changed = existing is not None and _floorplan_geometry_changed(
            prior_fp, fp
        )

        data = existing if existing is not None else store.load_or_init(floorplan=fp)
        if mode == "room":
            quiet = data.get("quiet_baseline")
            if not isinstance(quiet, Mapping) or not quiet:
                return {
                    "status": STATE_STANDBY,
                    "reason": "QUIET_BASELINE_MISSING",
                    "room_id": room_id,
                    "calibration_path": str(calibration_path),
                }
            if geometry_changed:
                return {
                    "status": STATE_STANDBY,
                    "reason": "GEOMETRY_CHANGED_RECALIBRATE_QUIET",
                    "room_id": room_id,
                    "calibration_path": str(calibration_path),
                }

        data["floorplan"] = fp.to_dict()

        if mode == "quiet":
            baseline = build_quiet_baseline(frames, min_samples=min_samples)
            if not baseline:
                return {
                    "status": "STANDBY",
                    "reason": "INSUFFICIENT_QUIET_SAMPLES",
                    "calibration_path": str(calibration_path),
                    "bssids_recorded": 0,
                }
            new_epoch = new_baseline_epoch()
            data["quiet_baseline"] = baseline
            data["quiet_baseline_epoch"] = new_epoch
            recomputed_rooms: List[str] = []
            invalidated_rooms: List[str] = []
            expected_anchor_dict = fp.tablet_anchor.to_dict()
            rooms_dict = data.get("rooms")
            if isinstance(rooms_dict, dict):
                for rid, profile in rooms_dict.items():
                    if not isinstance(profile, dict):
                        continue
                    was_calibrated = profile.get("calibrated") is True
                    if geometry_changed:
                        profile["bssid_profiles"] = {}
                        profile["sample_count"] = 0
                        profile["calibrated"] = False
                        if was_calibrated:
                            invalidated_rooms.append(rid)
                        continue
                    bssid_profs = profile.get("bssid_profiles")
                    if isinstance(bssid_profs, dict):
                        recomputed_profs: Dict[str, Dict[str, Any]] = {}
                        for b, p in bssid_profs.items():
                            if b not in baseline or not isinstance(p, Mapping):
                                continue
                            updated_p = recompute_bssid_profile(p, baseline[b])
                            if updated_p is not None:
                                recomputed_profs[b] = updated_p
                        profile["bssid_profiles"] = recomputed_profs
                        remaining_counts = [
                            int(p["sample_count"])
                            for p in recomputed_profs.values()
                            if isinstance(p, Mapping)
                            and not isinstance(p.get("sample_count"), bool)
                            and isinstance(p.get("sample_count"), (int, float))
                            and math.isfinite(float(p["sample_count"]))
                        ]
                        if remaining_counts:
                            profile["sample_count"] = max(remaining_counts)
                        elif not recomputed_profs:
                            profile["sample_count"] = 0
                    else:
                        recomputed_profs = {}
                        profile["bssid_profiles"] = {}
                        profile["sample_count"] = 0

                    if (
                        recomputed_profs
                        and was_calibrated
                        and is_room_calibrated(
                            profile,
                            baseline,
                            min_samples=min_samples,
                            expected_tablet_anchor=expected_anchor_dict,
                            expected_ceiling_z_m=fp.ceiling_z_m,
                        )
                    ):
                        profile["baseline_epoch"] = new_epoch
                        profile["calibrated"] = True
                        recomputed_rooms.append(rid)
                    else:
                        profile["calibrated"] = False
                        if was_calibrated:
                            invalidated_rooms.append(rid)
            recomputed_rooms.sort()
            invalidated_rooms.sort()
            store.save(data)
            return {
                "status": "OK",
                "mode": "quiet",
                "calibration_path": str(calibration_path),
                "bssids_recorded": len(baseline),
                "quiet_baseline_epoch": new_epoch,
                "recomputed_rooms": recomputed_rooms,
                "invalidated_rooms": invalidated_rooms,
                "updated_utc": data["updated_utc"],
            }

        raw_epoch = data.get("quiet_baseline_epoch")
        baseline_epoch = (
            raw_epoch
            if isinstance(raw_epoch, str) and raw_epoch.strip()
            else None
        )
        profile = build_room_profile(
            room_id,
            frames,
            quiet,
            min_samples=min_samples,
            recorded_utc=utc_iso(),
            baseline_epoch=baseline_epoch,
            tablet_anchor=fp.tablet_anchor.to_dict(),
            ceiling_z_m=fp.ceiling_z_m,
        )
        if not profile["calibrated"]:
            return {
                "status": "STANDBY",
                "reason": "INSUFFICIENT_ROOM_SAMPLES",
                "room_id": room_id,
                "calibration_path": str(calibration_path),
                "bssids_matched": len(profile["bssid_profiles"]),
            }
        rooms_dict = data.setdefault("rooms", {})
        rooms_dict[room_id] = profile
        store.save(data)
        return {
            "status": "OK",
            "mode": "room",
            "room_id": room_id,
            "calibration_path": str(calibration_path),
            "bssids_matched": len(profile["bssid_profiles"]),
            "sample_count": profile["sample_count"],
            "updated_utc": data["updated_utc"],
        }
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
        description="Calibrate stationary 3D RF room baselines into room_calibration.json."
    )
    parser.add_argument(
        "--mode",
        choices=("quiet", "room"),
        required=True,
        help="Calibration mode: 'quiet' baseline or 'room' walk-through profile.",
    )
    parser.add_argument(
        "--room-id",
        choices=ROOM_IDS,
        default=None,
        help="Target apartment room ID (required when --mode room).",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Lab output directory for room_calibration.json.",
    )
    parser.add_argument(
        "--input-file",
        type=Path,
        default=None,
        help="Offline JSON/JSONL file containing measured per-BSSID scan frames.",
    )
    parser.add_argument(
        "--samples",
        type=_argparse_bounded_int(min_value=1, name="samples"),
        default=10,
        help="Number of live SCAN_RESULTS samples to collect when --input-file is omitted.",
    )
    parser.add_argument(
        "--interval-s",
        type=argparse_non_negative_float,
        default=DEFAULT_MIN_SCAN_INTERVAL_S,
        help="Delay in seconds between live SCAN_RESULTS samples.",
    )
    parser.add_argument(
        "--min-samples",
        type=_argparse_bounded_int(
            min_value=DEFAULT_MIN_CALIBRATION_SAMPLES,
            name="min-samples",
        ),
        default=DEFAULT_MIN_CALIBRATION_SAMPLES,
        help="Minimum samples per BSSID required to accept a profile.",
    )
    parser.add_argument(
        "--ceiling-z",
        type=argparse_positive_float,
        default=None,
        help=f"Ceiling height in meters (default {DEFAULT_CEILING_Z_M}).",
    )
    parser.add_argument(
        "--tablet-anchor",
        type=str,
        default=None,
        help="Stationary tablet anchor coordinates 'x,y,z' in meters.",
    )
    parser.add_argument(
        "--ap-anchor",
        action="append",
        default=[],
        help="Optional AP anchor 'bssid=x,y,z[,freq_mhz[,label]]' (repeatable).",
    )
    parser.add_argument(
        "--wpa-sock",
        type=str,
        default=None,
        help="Optional wpa_supplicant control socket path for live sampling.",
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
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    if args.mode == "room" and not args.room_id:
        parser.error("--room-id is required when --mode room")
    if args.min_samples < DEFAULT_MIN_CALIBRATION_SAMPLES:
        parser.error(
            f"--min-samples must be >= {DEFAULT_MIN_CALIBRATION_SAMPLES} "
            f"(got {args.min_samples})"
        )

    cal_path = args.out_dir / "room_calibration.json"
    tablet_xyz = parse_xyz(args.tablet_anchor) if args.tablet_anchor else None
    ap_list = [parse_ap_anchor_spec(spec) for spec in args.ap_anchor]

    lock_path = RoomCalibrationStore(cal_path).lock_path
    lock = LabInstanceLock(lock_path)
    lock_res = lock.try_acquire()
    if not lock_res.acquired:
        result = _lock_standby_result(
            lock_res=lock_res,
            lock_path=lock_path,
            mode=args.mode,
            calibration_path=cal_path,
            room_id=args.room_id,
        )
        if args.json:
            print(json.dumps(result, indent=2, sort_keys=True))
        else:
            print(
                f"[RFMAP CALIBRATE] status={result['status']} "
                f"reason={result['reason']} mode={args.mode} path={cal_path}"
            )
        return 1

    try:
        if args.input_file is not None:
            frames = load_frames_from_file(args.input_file)
        else:
            frames = collect_live_wpa_frames(
                samples=args.samples,
                interval_s=args.interval_s,
                sock_path=args.wpa_sock,
                min_scan_interval_s=args.min_scan_interval_s,
                scan_settle_s=args.scan_settle_s,
            )

        result = run_calibration(
            mode=args.mode,
            calibration_path=cal_path,
            frames=frames,
            room_id=args.room_id,
            ceiling_z_m=args.ceiling_z,
            tablet_anchor=tablet_xyz,
            ap_anchors=ap_list,
            min_samples=args.min_samples,
            acquire_lock=False,
            lock_path=lock_path,
        )
    finally:
        lock.release()
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(
            f"[RFMAP CALIBRATE] status={result['status']} mode={args.mode} "
            f"path={cal_path}"
        )
    return 0 if result["status"] == "OK" else 1


if __name__ == "__main__":
    raise SystemExit(main())
