#!/usr/bin/env python3
"""DEPRECATED: Retired standalone room-mapping daemon.

All multi-radio PHY weighting, upstream adapters (``wifi_motion_lab``,
``wifi_phy_probe``, ``lte_phy_tap``, ``rtl_sdr``, ``sensor_probe``), and
stationary tilt-guard logic have been consolidated into the canonical 8-room
3D room-mapping engine under ``deck/lab/rfmap/``:

- Calibration: ``python3 deck/lab/rfmap/calibrate.py``
- Live worker: ``DECK_LAB_RFMAP=1 python3 deck/lab/rfmap/worker.py``
- Graduation gates: ``python3 deck/lab/rfmap/gates.py --json``

``/data/local/lab/rfmap/`` is now the sole stationary room-mapping runtime
directory. This module no longer runs as a separate state-writing daemon.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from deck.lab.rfmap import (
    DEFAULT_CALIBRATION_PATH,
    DEFAULT_EVENTS_PATH,
    DEFAULT_LOCK_PATH,
    DEFAULT_OUT_DIR,
    DEFAULT_STATE_PATH,
)
from deck.lab.rfmap.adapters import (
    BAND_24GHZ,
    BAND_5GHZ,
    BAND_WEIGHT_24GHZ,
    BAND_WEIGHT_5GHZ,
    BAND_WEIGHT_UNKNOWN,
    DEFAULT_LTE_DIR,
    DEFAULT_LTE_STATE_FILE,
    DEFAULT_LTE_VAR_THRESHOLD,
    DEFAULT_MAX_AGE_S,
    DEFAULT_MAX_TILT_DELTA_DEG,
    DEFAULT_MOTION_EVENTS_FILE,
    DEFAULT_MOTION_STATE_FILE,
    DEFAULT_PHY_DB_FILE,
    DEFAULT_PHY_JSONL_FILE,
    DEFAULT_RTL_DIR,
    DEFAULT_RTL_VAR_THRESHOLD,
    DEFAULT_SENSOR_JSONL_FILE,
    DEFAULT_SENSOR_STATE_FILE,
    DEFAULT_WINDOW_S,
    WIDTH_WEIGHTS_MHZ,
    classify_band,
    compute_link_weight,
    parse_channel_width_mhz,
    parse_ts_epoch,
    read_lte_phy_adapter,
    read_rtl_sdr_adapter,
    read_sensor_orientation_adapter,
    read_wifi_motion_observations,
    read_wifi_phy_metadata,
)

DEPRECATION_NOTICE = (
    "DEPRECATED: deck/lab/rf_room_map.py has been retired as an independent daemon.\n"
    "Use the unified 8-room 3D engine under deck/lab/rfmap/ instead:\n"
    "  Calibration : python3 deck/lab/rfmap/calibrate.py --mode quiet|room\n"
    "  Live worker : DECK_LAB_RFMAP=1 python3 deck/lab/rfmap/worker.py\n"
    "  Gates       : python3 deck/lab/rfmap/gates.py --json\n"
    f"Runtime dir    : {DEFAULT_OUT_DIR}"
)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "DEPRECATED: Retired daemon. Use deck/lab/rfmap/calibrate.py and "
            "deck/lab/rfmap/worker.py instead."
        )
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the deprecation notice as JSON.",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_arg_parser()
    args, _unknown = parser.parse_known_args(argv)
    payload = {
        "status": "DEPRECATED",
        "reason": "RF_ROOM_MAP_RETIRED",
        "message": DEPRECATION_NOTICE,
        "replacements": {
            "calibrate": "deck/lab/rfmap/calibrate.py",
            "worker": "deck/lab/rfmap/worker.py",
            "gates": "deck/lab/rfmap/gates.py",
            "adapters": "deck/lab/rfmap/adapters.py",
        },
        "runtime_dir": str(DEFAULT_OUT_DIR),
        "calibration_path": str(DEFAULT_CALIBRATION_PATH),
        "state_path": str(DEFAULT_STATE_PATH),
        "events_path": str(DEFAULT_EVENTS_PATH),
        "lock_path": str(DEFAULT_LOCK_PATH),
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True), flush=True)
    else:
        print(DEPRECATION_NOTICE, file=sys.stderr, flush=True)
    return 2


__all__ = [
    "BAND_24GHZ",
    "BAND_5GHZ",
    "BAND_WEIGHT_24GHZ",
    "BAND_WEIGHT_5GHZ",
    "BAND_WEIGHT_UNKNOWN",
    "DEFAULT_LTE_DIR",
    "DEFAULT_LTE_STATE_FILE",
    "DEFAULT_LTE_VAR_THRESHOLD",
    "DEFAULT_MAX_AGE_S",
    "DEFAULT_MAX_TILT_DELTA_DEG",
    "DEFAULT_MOTION_EVENTS_FILE",
    "DEFAULT_MOTION_STATE_FILE",
    "DEFAULT_PHY_DB_FILE",
    "DEFAULT_PHY_JSONL_FILE",
    "DEFAULT_RTL_DIR",
    "DEFAULT_RTL_VAR_THRESHOLD",
    "DEFAULT_SENSOR_JSONL_FILE",
    "DEFAULT_SENSOR_STATE_FILE",
    "DEFAULT_WINDOW_S",
    "DEPRECATION_NOTICE",
    "WIDTH_WEIGHTS_MHZ",
    "build_arg_parser",
    "classify_band",
    "compute_link_weight",
    "main",
    "parse_channel_width_mhz",
    "parse_ts_epoch",
    "read_lte_phy_adapter",
    "read_rtl_sdr_adapter",
    "read_sensor_orientation_adapter",
    "read_wifi_motion_observations",
    "read_wifi_phy_metadata",
]


if __name__ == "__main__":
    raise SystemExit(main())
