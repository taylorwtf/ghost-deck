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
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.rfmap import DEFAULT_OUT_DIR
from deck.lab.rfmap.floorplan import (
    APAnchor,
    DEFAULT_CEILING_Z_M,
    FloorplanConfig,
    Point3D,
    load_floorplan,
)
from deck.lab.rfmap.live_wpa import (
    DEFAULT_MIN_SCAN_INTERVAL_S,
    LiveWpaSampler,
)
from deck.lab.rfmap.model import (
    DEFAULT_MIN_CALIBRATION_SAMPLES,
    RoomCalibrationStore,
    build_quiet_baseline,
    build_room_profile,
)
from deck.lab.runtime import load_jsonl, utc_iso


def parse_xyz(raw: str) -> Tuple[float, float, float]:
    """Parse ``x,y,z`` coordinate string in meters."""
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 3:
        raise ValueError(f"Expected x,y,z coordinates, got: {raw!r}")
    return (float(parts[0]), float(parts[1]), float(parts[2]))


def parse_ap_anchor_spec(spec: str) -> APAnchor:
    """Parse ``bssid=x,y,z[,freq_mhz[,label]]`` into an ``APAnchor``."""
    if "=" not in spec:
        raise ValueError(f"Expected bssid=x,y,z[,freq_mhz], got: {spec!r}")
    bssid, rest = spec.split("=", 1)
    parts = [p.strip() for p in rest.split(",")]
    if len(parts) < 3:
        raise ValueError(f"Expected at least x,y,z for AP anchor {bssid!r}")
    x, y, z = float(parts[0]), float(parts[1]), float(parts[2])
    freq_mhz = float(parts[3]) if len(parts) >= 4 and parts[3] else 2437.0
    label = parts[4] if len(parts) >= 5 else ""
    return APAnchor(
        bssid=bssid.strip().lower(),
        position=Point3D(x=x, y=y, z=z),
        freq_mhz=freq_mhz,
        label=label,
    )


def load_frames_from_file(path: Path) -> List[Dict[str, Any]]:
    """Load calibration frames from a JSON array/object or JSONL capture file."""
    text = path.read_text(encoding="utf-8", errors="replace").strip()
    if not text:
        return []
    if path.suffix.lower() == ".jsonl":
        return load_jsonl(path, skip_invalid=True)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return load_jsonl(path, skip_invalid=True)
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
    wpa_client: Optional[Any] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> List[Dict[str, Any]]:
    """Collect measured multi-BSSID frames from wpa_supplicant SCAN_RESULTS."""
    count = max(1, int(samples))
    delay = max(0.0, float(interval_s))
    frames: List[Dict[str, Any]] = []
    with LiveWpaSampler(
        sock_path=sock_path,
        min_scan_interval_s=min_scan_interval_s,
        client=wpa_client,
        sleep_fn=sleep_fn,
    ) as sampler:
        for idx in range(count):
            frame = sampler.sample_frame()
            if frame is not None:
                frames.append(frame)
            if idx + 1 < count and delay > 0.0:
                sleep_fn(delay)
    return frames


def run_calibration(
    *,
    mode: str,
    calibration_path: Path,
    frames: Sequence[Mapping[str, Any]],
    room_id: Optional[str] = None,
    floorplan: Optional[FloorplanConfig] = None,
    ceiling_z_m: Optional[float] = None,
    tablet_anchor: Optional[Tuple[float, float, float]] = None,
    ap_anchors: Optional[Sequence[APAnchor]] = None,
    min_samples: int = DEFAULT_MIN_CALIBRATION_SAMPLES,
) -> Dict[str, Any]:
    """Update and atomically save ``room_calibration.json`` from measured frames."""
    store = RoomCalibrationStore(calibration_path)
    existing = store.load()

    if floorplan is not None:
        fp = floorplan
    elif existing is not None and isinstance(existing.get("floorplan"), Mapping):
        fp = FloorplanConfig.from_dict(existing["floorplan"])
    else:
        fp = FloorplanConfig.default()

    # Apply explicit geometry overrides while preserving custom rooms and metadata
    ap_overrides = {ap.bssid: ap for ap in ap_anchors} if ap_anchors else None
    fp = fp.with_overrides(
        ceiling_z_m=ceiling_z_m,
        tablet_anchor=tablet_anchor,
        ap_anchors=ap_overrides,
    )

    data = existing if existing is not None else store.load_or_init(floorplan=fp)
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
        data["quiet_baseline"] = baseline
        store.save(data)
        return {
            "status": "OK",
            "mode": "quiet",
            "calibration_path": str(calibration_path),
            "bssids_recorded": len(baseline),
            "updated_utc": data["updated_utc"],
        }

    if mode == "room":
        if not room_id or room_id not in fp.room_ids:
            raise ValueError(
                f"Invalid room_id {room_id!r}; expected one of {fp.room_ids}"
            )
        quiet = data.get("quiet_baseline")
        if not isinstance(quiet, Mapping) or not quiet:
            return {
                "status": "STANDBY",
                "reason": "QUIET_BASELINE_MISSING",
                "room_id": room_id,
                "calibration_path": str(calibration_path),
            }
        profile = build_room_profile(
            room_id,
            frames,
            quiet,
            min_samples=min_samples,
            recorded_utc=utc_iso(),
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

    raise ValueError(f"Unsupported calibration mode: {mode!r}")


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
        type=str,
        default=None,
        help="Target floorplan room ID (required when --mode room).",
    )
    parser.add_argument(
        "--floorplan-file",
        type=Path,
        default=None,
        help="Optional custom floorplan JSON file to initialize or override geometry.",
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
        type=int,
        default=10,
        help="Number of live SCAN_RESULTS samples to collect when --input-file is omitted.",
    )
    parser.add_argument(
        "--interval-s",
        type=float,
        default=1.0,
        help="Delay in seconds between live SCAN_RESULTS samples.",
    )
    parser.add_argument(
        "--min-samples",
        type=int,
        default=DEFAULT_MIN_CALIBRATION_SAMPLES,
        help="Minimum samples per BSSID required to accept a profile.",
    )
    parser.add_argument(
        "--ceiling-z",
        type=float,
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
        type=float,
        default=DEFAULT_MIN_SCAN_INTERVAL_S,
        help="Minimum interval in seconds between active SCAN commands.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    if args.mode == "room" and not args.room_id:
        parser.error("--room-id is required when --mode room")

    cal_path = args.out_dir / "room_calibration.json"
    if args.input_file is not None:
        frames = load_frames_from_file(args.input_file)
    else:
        frames = collect_live_wpa_frames(
            samples=args.samples,
            interval_s=args.interval_s,
            sock_path=args.wpa_sock,
            min_scan_interval_s=args.min_scan_interval_s,
        )

    tablet_xyz = parse_xyz(args.tablet_anchor) if args.tablet_anchor else None
    ap_list = [parse_ap_anchor_spec(spec) for spec in args.ap_anchor]
    custom_floorplan: Optional[FloorplanConfig] = None
    if args.floorplan_file is not None:
        if not args.floorplan_file.is_file():
            raise FileNotFoundError(f"Floorplan file not found: {args.floorplan_file}")
        custom_floorplan = load_floorplan(args.floorplan_file)

    result = run_calibration(
        mode=args.mode,
        calibration_path=cal_path,
        frames=frames,
        room_id=args.room_id,
        floorplan=custom_floorplan,
        ceiling_z_m=args.ceiling_z,
        tablet_anchor=tablet_xyz,
        ap_anchors=ap_list,
        min_samples=args.min_samples,
    )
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
