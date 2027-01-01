"""Stationary calibration & Bayesian/cosine-similarity 3D room occupancy scorer.

Maps live per-BSSID RF multipath perturbation vectors (and optional AP anchor
3D Fresnel link-to-room intersection weights) to per-room occupancy states
(``OCCUPIED``, ``QUIET``, ``STANDBY``), posterior probabilities, and 3D
bounding-volume confidences for all 8 apartment rooms in ``amap_es56.js``.

Guardrails:
- Strict ZERO-MOCK:
  - Uncalibrated rooms always emit ``STANDBY`` (``UNCALIBRATED``) with ``null``
    probability and confidence.
  - Stale or missing RF inputs always emit ``STANDBY`` (``STALE_RF_INPUT`` /
    ``NO_RF_INPUT``) across all rooms.
  - Never synthesizes BSSIDs, RSSI values, or occupancy.
- OFFLINE-FIRST: Python 3 standard library only (no NumPy/SciPy).
"""

from __future__ import annotations

import dataclasses
import math
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from deck.lab.rfmap import (
    DEFAULT_CALIBRATION_PATH,
    REASON_DEVICE_ORIENTATION_SHIFTED,
    REASON_NO_OVERLAPPING_BSSIDS,
    REASON_NO_RF_INPUT,
    REASON_OK,
    REASON_STALE_RF_INPUT,
    REASON_UNCALIBRATED,
    STATE_OCCUPIED,
    STATE_QUIET,
    STATE_STANDBY,
    VALID_ROOM_STATES,
)
from deck.lab.rfmap.floorplan import APAnchor, FloorplanConfig, ROOM_IDS
from deck.lab.runtime import load_json_opt, utc_iso, write_json_atomic

try:
    from deck.lab.validation import (
        require_bounded_float,
        require_int,
        require_non_negative_float,
        require_positive_float,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = Path(__file__).resolve().parent.parent
    if str(_lab_dir) not in sys.path:
        sys.path.append(str(_lab_dir))
    from validation import (  # type: ignore
        require_bounded_float,
        require_int,
        require_non_negative_float,
        require_positive_float,
    )

SCHEMA_VERSION = 1
MIN_VALID_RSSI_DBM = -120.0
MAX_VALID_RSSI_DBM = -1.0
DEFAULT_MIN_CALIBRATION_SAMPLES = 3
DEFAULT_MAX_STALE_SEC = 30.0
DEFAULT_MIN_STD_DBM = 0.35
DEFAULT_MIN_PERTURBATION_STD = 0.6
DEFAULT_QUIET_ENERGY_THRESHOLD = 0.85
DEFAULT_OCCUPIED_PROB_THRESHOLD = 0.45
DEFAULT_COSINE_WEIGHT = 0.40
DEFAULT_BAYES_WEIGHT = 0.60
DEFAULT_FRESNEL_ALPHA = 0.50
GEOMETRY_TOL_M = 1e-4


def _parse_finite_geometry_float(value: Any) -> Optional[float]:
    """Return a finite float for a geometry coordinate/height, rejecting bools."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    v = float(value)
    return v if math.isfinite(v) else None


def _parse_tablet_anchor(anchor: Any) -> Optional[Tuple[float, float, float]]:
    """Parse ``{'x': ..., 'y': ..., 'z': ...}`` into finite ``(x, y, z)`` or None."""
    if not isinstance(anchor, Mapping):
        return None
    coords: List[float] = []
    for axis in ("x", "y", "z"):
        if axis not in anchor:
            return None
        val = _parse_finite_geometry_float(anchor[axis])
        if val is None:
            return None
        coords.append(val)
    return (coords[0], coords[1], coords[2])


def _parse_ceiling_z_m(value: Any) -> Optional[float]:
    """Parse a finite positive ceiling height in meters, or None if malformed."""
    v = _parse_finite_geometry_float(value)
    if v is None or v <= 0.0:
        return None
    return v


def is_valid_rssi(value: Any) -> bool:
    """Return True if value is a physically plausible Wi-Fi RSSI in dBm."""
    if value is None or isinstance(value, bool):
        return False
    try:
        v = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(v) and MIN_VALID_RSSI_DBM <= v <= MAX_VALID_RSSI_DBM


def is_valid_variance(value: Any) -> bool:
    """Return True if value is a finite, non-negative RSSI variance in dBm^2."""
    if value is None or isinstance(value, bool):
        return False
    try:
        v = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(v) and v >= 0.0


def parse_finite_timestamp(value: Any) -> Optional[float]:
    """Return a finite float timestamp, or None for missing/bool/non-finite inputs."""
    if value is None or isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return v if math.isfinite(v) else None


def normalize_bssid(bssid: Any) -> Optional[str]:
    """Normalize a BSSID string to lowercase or return None if invalid."""
    if not isinstance(bssid, str):
        return None
    cleaned = bssid.strip().lower()
    if not cleaned or ":" not in cleaned:
        return None
    return cleaned


def _mean_and_variance(values: Sequence[float]) -> Tuple[float, float]:
    n = len(values)
    if n == 0:
        return 0.0, 0.0
    mean = sum(values) / n
    if n == 1:
        return mean, 0.0
    var = sum((x - mean) ** 2 for x in values) / n
    return mean, var


def compute_bssid_perturbation(
    *,
    live_rssi_dbm: Optional[float],
    live_variance_dbm2: Optional[float],
    quiet_mean_dbm: float,
    quiet_variance_dbm2: float,
    quiet_std_dbm: float,
    min_std_dbm: float = DEFAULT_MIN_STD_DBM,
) -> float:
    """Compute non-negative RF multipath perturbation magnitude for one BSSID.

    Combines normalized RSSI level shift ``|live - quiet_mean| / std`` and
    excess multipath variance ``sqrt(max(0, live_var - quiet_var)) / std``.
    """
    eff_std = max(float(quiet_std_dbm), float(min_std_dbm))
    delta_term = 0.0
    if live_rssi_dbm is not None and is_valid_rssi(live_rssi_dbm):
        delta_term = abs(float(live_rssi_dbm) - float(quiet_mean_dbm)) / eff_std

    var_term = 0.0
    if live_variance_dbm2 is not None and is_valid_variance(live_variance_dbm2):
        excess_var = max(0.0, float(live_variance_dbm2) - float(quiet_variance_dbm2))
        var_term = math.sqrt(excess_var) / eff_std

    return round(math.hypot(delta_term, var_term), 6)


def extract_bssid_series(
    frames: Sequence[Mapping[str, Any]],
) -> Dict[str, List[float]]:
    """Aggregate RSSI time-series per BSSID from a sequence of scan frames.

    Each frame may be either:
    - ``{"bssids": {"aa:bb:...": -55.0, ...}}``
    - ``{"ambient_bssids": [{"bssid": "aa:bb:...", "rssi_dbm": -55.0}, ...]}``
    - ``{"bssid": "aa:bb:...", "rssi_dbm": -55.0}``
    """
    series: Dict[str, List[float]] = {}
    for frame in frames:
        if not isinstance(frame, Mapping):
            continue
        if isinstance(frame.get("bssids"), Mapping):
            for raw_b, raw_val in frame["bssids"].items():
                bssid = normalize_bssid(raw_b)
                if bssid is None:
                    continue
                if isinstance(raw_val, Mapping):
                    rssi = raw_val.get("rssi_dbm", raw_val.get("rssi"))
                else:
                    rssi = raw_val
                if is_valid_rssi(rssi):
                    series.setdefault(bssid, []).append(float(rssi))
        elif isinstance(frame.get("ambient_bssids"), Sequence):
            for entry in frame["ambient_bssids"]:
                if not isinstance(entry, Mapping):
                    continue
                bssid = normalize_bssid(entry.get("bssid"))
                rssi = entry.get("rssi_dbm", entry.get("rssi"))
                if bssid and is_valid_rssi(rssi):
                    series.setdefault(bssid, []).append(float(rssi))
        elif "bssid" in frame:
            bssid = normalize_bssid(frame.get("bssid"))
            rssi = frame.get("rssi_dbm", frame.get("rssi"))
            if bssid and is_valid_rssi(rssi):
                series.setdefault(bssid, []).append(float(rssi))
    return series


def build_quiet_baseline(
    frames: Sequence[Mapping[str, Any]],
    *,
    min_samples: int = DEFAULT_MIN_CALIBRATION_SAMPLES,
) -> Dict[str, Dict[str, Any]]:
    """Build per-BSSID quiet-room RSSI mean/variance baseline from measured frames."""
    series = extract_bssid_series(frames)
    baseline: Dict[str, Dict[str, Any]] = {}
    for bssid, vals in sorted(series.items()):
        if len(vals) < min_samples:
            continue
        mean, var = _mean_and_variance(vals)
        baseline[bssid] = {
            "mean_rssi_dbm": round(mean, 4),
            "variance_dbm2": round(var, 6),
            "std_dbm": round(math.sqrt(var), 4),
            "sample_count": len(vals),
        }
    return baseline


def new_baseline_epoch() -> str:
    """Return a unique opaque identifier for a quiet baseline calibration epoch."""
    return uuid.uuid4().hex


def _is_finite_number(value: Any) -> bool:
    """Return True if value is a finite JSON number (excluding bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _is_finite_nonneg_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    v = float(value)
    return math.isfinite(v) and v >= 0.0


def _parse_quiet_baseline_entry(
    entry: Any,
) -> Optional[Tuple[float, float, float]]:
    """Parse a quiet_baseline BSSID entry into ``(mean, var, std)`` or None."""
    if not isinstance(entry, Mapping):
        return None
    raw_q_mean = entry.get("mean_rssi_dbm")
    if (
        isinstance(raw_q_mean, bool)
        or not isinstance(raw_q_mean, (int, float))
        or not is_valid_rssi(raw_q_mean)
    ):
        return None
    raw_q_var = entry.get("variance_dbm2", 0.0)
    if not _is_finite_nonneg_number(raw_q_var):
        return None
    q_var = float(raw_q_var)
    if "std_dbm" in entry:
        raw_q_std = entry["std_dbm"]
        if not _is_finite_nonneg_number(raw_q_std):
            return None
        q_std = float(raw_q_std)
    else:
        q_std = math.sqrt(q_var)
    return float(raw_q_mean), q_var, q_std


def _parse_room_bssid_perturbation(entry: Any) -> Optional[float]:
    """Parse a room bssid_profiles entry into a finite non-negative perturbation or None."""
    if not isinstance(entry, Mapping):
        return None
    raw_pert = entry.get("perturbation_score", 0.0)
    if not _is_finite_nonneg_number(raw_pert):
        return None
    return float(raw_pert)


def recompute_bssid_profile(
    profile_entry: Mapping[str, Any],
    quiet_entry: Mapping[str, Any],
) -> Optional[Dict[str, Any]]:
    """Recompute derived perturbation fields for one BSSID against ``quiet_entry``.

    Returns a new dict with updated ``delta_rssi_dbm``, ``variance_ratio``,
    ``perturbation_score``, and ``std_dbm``, or ``None`` if raw ``mean_rssi_dbm``
    or ``variance_dbm2`` statistics are missing or invalid (strict ZERO-MOCK).
    """
    raw_mean = profile_entry.get("mean_rssi_dbm")
    raw_var = profile_entry.get("variance_dbm2")
    if (
        isinstance(raw_mean, bool)
        or not isinstance(raw_mean, (int, float))
        or not is_valid_rssi(raw_mean)
        or not _is_finite_nonneg_number(raw_var)
    ):
        return None

    raw_q_mean = quiet_entry.get("mean_rssi_dbm")
    raw_q_var = quiet_entry.get("variance_dbm2")
    if (
        isinstance(raw_q_mean, bool)
        or not isinstance(raw_q_mean, (int, float))
        or not is_valid_rssi(raw_q_mean)
        or not _is_finite_nonneg_number(raw_q_var)
    ):
        return None

    mean = float(raw_mean)
    var = float(raw_var)
    std = math.sqrt(var)
    q_mean = float(raw_q_mean)
    q_var = float(raw_q_var)
    raw_q_std = quiet_entry.get("std_dbm")
    q_std = (
        float(raw_q_std)
        if _is_finite_nonneg_number(raw_q_std)
        else math.sqrt(q_var)
    )

    delta_rssi = mean - q_mean
    var_ratio = (var + 1e-4) / (q_var + 1e-4)
    pert = compute_bssid_perturbation(
        live_rssi_dbm=mean,
        live_variance_dbm2=var,
        quiet_mean_dbm=q_mean,
        quiet_variance_dbm2=q_var,
        quiet_std_dbm=q_std,
    )

    updated = dict(profile_entry)
    updated.update(
        {
            "mean_rssi_dbm": round(mean, 4),
            "variance_dbm2": round(var, 6),
            "std_dbm": round(std, 4),
            "delta_rssi_dbm": round(delta_rssi, 4),
            "variance_ratio": round(var_ratio, 4),
            "perturbation_score": round(pert, 6),
        }
    )
    return updated


def build_room_profile(
    room_id: str,
    frames: Sequence[Mapping[str, Any]],
    quiet_baseline: Mapping[str, Mapping[str, Any]],
    *,
    min_samples: int = DEFAULT_MIN_CALIBRATION_SAMPLES,
    recorded_utc: Optional[str] = None,
    baseline_epoch: Optional[str] = None,
    tablet_anchor: Optional[Mapping[str, Any]] = None,
    ceiling_z_m: Optional[float] = None,
) -> Dict[str, Any]:
    """Build a calibrated per-BSSID multipath perturbation profile for ``room_id``."""
    parsed_anchor: Optional[Dict[str, float]] = None
    if tablet_anchor is not None:
        raw_anchor = (
            tablet_anchor.to_dict()
            if hasattr(tablet_anchor, "to_dict") and callable(tablet_anchor.to_dict)
            else tablet_anchor
        )
        coords = _parse_tablet_anchor(raw_anchor)
        if coords is None:
            raise ValueError(
                f"tablet_anchor must be a mapping with finite x, y, z, got {tablet_anchor!r}"
            )
        parsed_anchor = {
            "x": round(coords[0], 4),
            "y": round(coords[1], 4),
            "z": round(coords[2], 4),
        }
    parsed_ceiling: Optional[float] = None
    if ceiling_z_m is not None:
        parsed_ceiling = _parse_ceiling_z_m(ceiling_z_m)
        if parsed_ceiling is None:
            raise ValueError(
                f"ceiling_z_m must be a finite positive number, got {ceiling_z_m!r}"
            )

    series = extract_bssid_series(frames)
    bssid_profiles: Dict[str, Dict[str, Any]] = {}
    max_samples = 0

    if isinstance(quiet_baseline, Mapping):
        for bssid, vals in sorted(series.items()):
            if len(vals) < min_samples:
                continue
            if bssid not in quiet_baseline:
                continue
            parsed_q = _parse_quiet_baseline_entry(quiet_baseline[bssid])
            if parsed_q is None:
                continue
            q_mean, q_var, q_std = parsed_q

            mean, var = _mean_and_variance(vals)
            std = math.sqrt(var)
            delta_rssi = mean - q_mean
            var_ratio = (var + 1e-4) / (q_var + 1e-4)
            pert = compute_bssid_perturbation(
                live_rssi_dbm=mean,
                live_variance_dbm2=var,
                quiet_mean_dbm=q_mean,
                quiet_variance_dbm2=q_var,
                quiet_std_dbm=q_std,
            )
            bssid_profiles[bssid] = {
                "mean_rssi_dbm": round(mean, 4),
                "variance_dbm2": round(var, 6),
                "std_dbm": round(std, 4),
                "delta_rssi_dbm": round(delta_rssi, 4),
                "variance_ratio": round(var_ratio, 4),
                "perturbation_score": round(pert, 6),
                "sample_count": len(vals),
            }
            if len(vals) > max_samples:
                max_samples = len(vals)

    calibrated = len(bssid_profiles) > 0 and max_samples >= min_samples
    profile: Dict[str, Any] = {
        "room_id": room_id,
        "calibrated": calibrated,
        "sample_count": max_samples,
        "recorded_utc": recorded_utc or utc_iso(),
        "baseline_epoch": baseline_epoch,
        "bssid_profiles": bssid_profiles,
    }
    if parsed_anchor is not None:
        profile["tablet_anchor"] = parsed_anchor
    if parsed_ceiling is not None:
        profile["ceiling_z_m"] = parsed_ceiling
    return profile


def is_room_calibrated(
    room_profile: Any,
    quiet_baseline: Optional[Mapping[str, Any]],
    *,
    min_samples: int = DEFAULT_MIN_CALIBRATION_SAMPLES,
    quiet_baseline_epoch: Optional[str] = None,
    expected_tablet_anchor: Optional[Mapping[str, Any]] = None,
    expected_ceiling_z_m: Optional[float] = None,
) -> bool:
    """Return True if a room profile is actively calibrated and overlaps quiet_baseline."""
    if not isinstance(room_profile, Mapping) or room_profile.get("calibrated") is not True:
        return False
    if quiet_baseline_epoch is not None:
        if not isinstance(quiet_baseline_epoch, str) or not quiet_baseline_epoch.strip():
            return False
        room_epoch = room_profile.get("baseline_epoch")
        if not isinstance(room_epoch, str) or room_epoch != quiet_baseline_epoch:
            return False

    exp_anchor: Optional[Tuple[float, float, float]] = None
    if expected_tablet_anchor is not None:
        exp_anchor = _parse_tablet_anchor(expected_tablet_anchor)
        if exp_anchor is None:
            return False
    if "tablet_anchor" in room_profile:
        room_anchor = _parse_tablet_anchor(room_profile["tablet_anchor"])
        if room_anchor is None:
            return False
        if exp_anchor is not None and not all(
            math.isclose(r, e, rel_tol=0.0, abs_tol=GEOMETRY_TOL_M)
            for r, e in zip(room_anchor, exp_anchor)
        ):
            return False
    elif exp_anchor is not None:
        return False

    exp_ceiling: Optional[float] = None
    if expected_ceiling_z_m is not None:
        exp_ceiling = _parse_ceiling_z_m(expected_ceiling_z_m)
        if exp_ceiling is None:
            return False
    if "ceiling_z_m" in room_profile:
        room_ceiling = _parse_ceiling_z_m(room_profile["ceiling_z_m"])
        if room_ceiling is None:
            return False
        if exp_ceiling is not None and not math.isclose(
            room_ceiling, exp_ceiling, rel_tol=0.0, abs_tol=GEOMETRY_TOL_M
        ):
            return False
    elif exp_ceiling is not None:
        return False

    raw_count = room_profile.get("sample_count")
    if isinstance(raw_count, bool) or not isinstance(raw_count, (int, float)):
        return False
    if not math.isfinite(float(raw_count)) or int(raw_count) < min_samples:
        return False
    bssid_profs = room_profile.get("bssid_profiles")
    if not isinstance(bssid_profs, Mapping) or not bssid_profs:
        return False
    if not isinstance(quiet_baseline, Mapping) or not quiet_baseline:
        return False
    return any(
        bssid in quiet_baseline
        and _parse_quiet_baseline_entry(quiet_baseline[bssid]) is not None
        and _parse_room_bssid_perturbation(prof) is not None
        for bssid, prof in bssid_profs.items()
    )


def make_empty_calibration(
    floorplan: Optional[FloorplanConfig] = None,
    *,
    now_utc: Optional[str] = None,
) -> Dict[str, Any]:
    """Create an empty, uncalibrated room_calibration.json payload."""
    fp = floorplan or FloorplanConfig.default()
    ts_str = now_utc or utc_iso()
    return {
        "schema_version": SCHEMA_VERSION,
        "created_utc": ts_str,
        "updated_utc": ts_str,
        "floorplan": fp.to_dict(),
        "quiet_baseline": {},
        "rooms": {},
    }


class RoomCalibrationStore:
    """Atomic JSON persistence for ``room_calibration.json``."""

    def __init__(
        self,
        path: Union[str, Path] = DEFAULT_CALIBRATION_PATH,
        lock_path: Optional[Union[str, Path]] = None,
    ) -> None:
        self.path = Path(path)
        self.lock_path = (
            Path(lock_path)
            if lock_path is not None
            else self.path.parent / f"{self.path.stem}.lock"
        )

    def load(self) -> Optional[Dict[str, Any]]:
        data = load_json_opt(self.path)
        if not data or data.get("schema_version") != SCHEMA_VERSION:
            return None
        return data

    def load_or_init(
        self, floorplan: Optional[FloorplanConfig] = None
    ) -> Dict[str, Any]:
        existing = self.load()
        if existing is not None:
            return existing
        return make_empty_calibration(floorplan=floorplan)

    def save(self, payload: Dict[str, Any]) -> None:
        payload["schema_version"] = SCHEMA_VERSION
        payload["updated_utc"] = utc_iso()
        write_json_atomic(self.path, payload, mode=0o640)


@dataclasses.dataclass
class ScorerConfig:
    """Tuning parameters for the stationary 3D room occupancy scorer."""

    max_stale_sec: float = DEFAULT_MAX_STALE_SEC
    min_calibration_samples: int = DEFAULT_MIN_CALIBRATION_SAMPLES
    min_std_dbm: float = DEFAULT_MIN_STD_DBM
    min_perturbation_std: float = DEFAULT_MIN_PERTURBATION_STD
    quiet_energy_threshold: float = DEFAULT_QUIET_ENERGY_THRESHOLD
    occupied_prob_threshold: float = DEFAULT_OCCUPIED_PROB_THRESHOLD
    cosine_weight: float = DEFAULT_COSINE_WEIGHT
    bayes_weight: float = DEFAULT_BAYES_WEIGHT
    fresnel_alpha: float = DEFAULT_FRESNEL_ALPHA
    target_calibration_samples: int = 10

    def __post_init__(self) -> None:
        self.max_stale_sec = require_positive_float(
            self.max_stale_sec, "max_stale_sec"
        )
        self.min_calibration_samples = require_int(
            self.min_calibration_samples,
            "min_calibration_samples",
            min_value=1,
        )
        self.min_std_dbm = require_positive_float(self.min_std_dbm, "min_std_dbm")
        self.min_perturbation_std = require_positive_float(
            self.min_perturbation_std, "min_perturbation_std"
        )
        self.quiet_energy_threshold = require_non_negative_float(
            self.quiet_energy_threshold, "quiet_energy_threshold"
        )
        self.occupied_prob_threshold = require_bounded_float(
            self.occupied_prob_threshold,
            "occupied_prob_threshold",
            min_value=0.0,
            max_value=1.0,
        )
        self.cosine_weight = require_non_negative_float(
            self.cosine_weight, "cosine_weight"
        )
        self.bayes_weight = require_non_negative_float(
            self.bayes_weight, "bayes_weight"
        )
        self.fresnel_alpha = require_non_negative_float(
            self.fresnel_alpha, "fresnel_alpha"
        )
        self.target_calibration_samples = require_int(
            self.target_calibration_samples,
            "target_calibration_samples",
            min_value=1,
        )


def _weighted_cosine_similarity(
    live_vec: Mapping[str, float],
    room_vec: Mapping[str, float],
    bssids: Sequence[str],
    weights: Mapping[str, float],
) -> float:
    if len(bssids) == 1:
        bssid = bssids[0]
        lv = float(live_vec.get(bssid, 0.0))
        rv = float(room_vec.get(bssid, 0.0))
        if lv <= 1e-6 or rv <= 1e-6:
            return 0.0
        return max(0.0, min(1.0, min(lv, rv) / max(lv, rv)))
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for bssid in bssids:
        lv = float(live_vec.get(bssid, 0.0))
        rv = float(room_vec.get(bssid, 0.0))
        w = max(1e-6, float(weights.get(bssid, 1.0)))
        dot += w * lv * rv
        norm_a += w * lv * lv
        norm_b += w * rv * rv
    if norm_a <= 1e-12 or norm_b <= 1e-12:
        return 0.0
    return max(0.0, min(1.0, dot / math.sqrt(norm_a * norm_b)))


def _room_log_likelihood(
    live_vec: Mapping[str, float],
    room_vec: Mapping[str, float],
    bssids: Sequence[str],
    weights: Mapping[str, float],
    sigma: float,
) -> float:
    inv_2var = 0.5 / max(1e-6, sigma * sigma)
    total = 0.0
    for bssid in bssids:
        lv = float(live_vec.get(bssid, 0.0))
        rv = float(room_vec.get(bssid, 0.0))
        w = max(1e-6, float(weights.get(bssid, 1.0)))
        diff = lv - rv
        total -= w * (diff * diff) * inv_2var
    return total


def _quiet_log_likelihood(
    live_vec: Mapping[str, float],
    bssids: Sequence[str],
    weights: Mapping[str, float],
    sigma: float,
) -> float:
    inv_2var = 0.5 / max(1e-6, sigma * sigma)
    total = 0.0
    for bssid in bssids:
        lv = live_vec.get(bssid, 0.0)
        w = max(1e-6, float(weights.get(bssid, 1.0)))
        total -= w * (lv * lv) * inv_2var
    return total


def _softmax(log_scores: Mapping[str, float]) -> Dict[str, float]:
    if not log_scores:
        return {}
    m = max(log_scores.values())
    exps = {k: math.exp(max(-700.0, v - m)) for k, v in log_scores.items()}
    denom = sum(exps.values())
    if denom <= 0.0:
        n = len(log_scores)
        return {k: 1.0 / n for k in log_scores}
    return {k: v / denom for k, v in exps.items()}


def resolve_calibration_floorplan(
    calibration: Optional[Mapping[str, Any]],
) -> Tuple[FloorplanConfig, bool]:
    """Resolve ``FloorplanConfig`` and validity flag from a calibration mapping.

    Mirrors ``RoomOccupancyScorer.__init__`` so live scoring and Gate 2 enforce
    identical floorplan geometry:
    - Absent ``floorplan`` key (or non-mapping calibration) -> ``(FloorplanConfig.default(), True)``
    - Valid ``floorplan`` mapping -> ``(FloorplanConfig.from_dict(raw_fp), True)``
    - Non-mapping ``floorplan`` or ``FloorplanConfig.from_dict`` raising ``ValueError``
      -> ``(FloorplanConfig.default(), False)`` (fail closed)
    """
    if isinstance(calibration, Mapping) and "floorplan" in calibration:
        raw_fp = calibration["floorplan"]
        if isinstance(raw_fp, Mapping):
            try:
                return FloorplanConfig.from_dict(raw_fp), True
            except ValueError:
                return FloorplanConfig.default(), False
        return FloorplanConfig.default(), False
    return FloorplanConfig.default(), True


def validate_occupancy_state(
    state: Any,
    *,
    floorplan: Optional[FloorplanConfig] = None,
    calibrated_room_ids: Optional[Sequence[str]] = None,
    require_active: bool = True,
) -> List[str]:
    """Validate an ``occupancy_state.json`` payload against the shared RFMap contract.

    Enforces schema version, top-level state/reason, floorplan geometry parity
    (``floorplan_rev``, ``ceiling_z_m``, ``tablet_anchor`` within ``GEOMETRY_TOL_M``),
    finite non-negative ``perturbation_energy`` on active states, per-room RF evidence
    for ``OCCUPIED``/``QUIET`` rooms, strict ZERO-MOCK ``STANDBY`` invariants, room
    list completeness, and ``active_room`` cross-field consistency.

    Returns a list of human-readable failure strings (empty list means valid).
    """
    if not isinstance(state, Mapping):
        return ["occupancy_state must be a JSON object"]

    failures: List[str] = []

    state_ver = state.get("schema_version")
    if isinstance(state_ver, bool) or state_ver != SCHEMA_VERSION:
        failures.append(f"unexpected occupancy_state schema_version={state_ver}")

    overall_state = state.get("overall_state")
    if require_active:
        if overall_state not in (STATE_OCCUPIED, STATE_QUIET):
            failures.append(
                f"occupancy_state overall_state={overall_state} "
                f"(must be {STATE_OCCUPIED} or {STATE_QUIET})"
            )
    elif overall_state not in VALID_ROOM_STATES:
        failures.append(
            f"occupancy_state overall_state={overall_state} "
            f"(must be one of {sorted(VALID_ROOM_STATES)})"
        )

    state_reason = state.get("reason")
    if require_active or overall_state in (STATE_OCCUPIED, STATE_QUIET):
        if state_reason != REASON_OK:
            failures.append(
                f"occupancy_state reason={state_reason} (must be {REASON_OK})"
            )

    if floorplan is not None:
        state_rev = state.get("floorplan_rev")
        if (
            isinstance(state_rev, bool)
            or type(state_rev) is not type(floorplan.plan_rev)
            or state_rev != floorplan.plan_rev
        ):
            failures.append(
                f"occupancy_state floorplan_rev={state_rev!r} does not match "
                f"expected {floorplan.plan_rev!r}"
            )

        raw_ceiling = state.get("ceiling_z_m")
        parsed_ceiling = _parse_ceiling_z_m(raw_ceiling)
        if parsed_ceiling is None:
            failures.append(
                f"occupancy_state ceiling_z_m={raw_ceiling!r} is missing or invalid"
            )
        elif not math.isclose(
            parsed_ceiling,
            floorplan.ceiling_z_m,
            rel_tol=0.0,
            abs_tol=GEOMETRY_TOL_M,
        ):
            failures.append(
                f"occupancy_state ceiling_z_m={parsed_ceiling} does not match "
                f"expected {floorplan.ceiling_z_m} (tol={GEOMETRY_TOL_M}m)"
            )

        raw_anchor = state.get("tablet_anchor")
        parsed_anchor = _parse_tablet_anchor(raw_anchor)
        expected_anchor_dict = floorplan.tablet_anchor.to_dict()
        expected_anchor = _parse_tablet_anchor(expected_anchor_dict)
        if parsed_anchor is None:
            failures.append(
                f"occupancy_state tablet_anchor={raw_anchor!r} is missing or invalid"
            )
        elif expected_anchor is not None and not all(
            math.isclose(s, e, rel_tol=0.0, abs_tol=GEOMETRY_TOL_M)
            for s, e in zip(parsed_anchor, expected_anchor)
        ):
            failures.append(
                f"occupancy_state tablet_anchor={raw_anchor!r} does not match "
                f"expected {expected_anchor_dict!r} (tol={GEOMETRY_TOL_M}m)"
            )

    if overall_state in (STATE_OCCUPIED, STATE_QUIET):
        pert_energy = state.get("perturbation_energy")
        if not _is_finite_nonneg_number(pert_energy):
            failures.append(
                f"occupancy_state perturbation_energy={pert_energy!r} "
                f"must be a finite non-negative number"
            )

    calibrated_set = (
        set(calibrated_room_ids) if calibrated_room_ids is not None else None
    )
    expected_room_ids = floorplan.room_ids if floorplan is not None else ROOM_IDS
    expected_room_set = set(expected_room_ids)
    active_room = state.get("active_room")
    state_rooms = state.get("rooms")
    if not isinstance(state_rooms, list):
        failures.append(
            f"occupancy_state.json must report all {len(expected_room_ids)} rooms"
        )
    else:
        seen_ids: List[str] = []
        seen_set = set()
        scored_calibrated_ids = set()
        room_states_by_id: Dict[str, Any] = {}
        occupied_room_ids: List[str] = []
        duplicate_ids: List[str] = []
        unknown_ids: List[str] = []
        is_active_overall = require_active or overall_state in (
            STATE_OCCUPIED,
            STATE_QUIET,
        )

        for r in state_rooms:
            if not isinstance(r, Mapping):
                failures.append("invalid room entry in occupancy_state.json")
                continue
            rid = r.get("room_id")
            if rid not in expected_room_set:
                unknown_ids.append(str(rid))
            elif rid in seen_set:
                duplicate_ids.append(str(rid))
            else:
                seen_ids.append(str(rid))
                seen_set.add(str(rid))

            r_state = r.get("state")
            r_prob = r.get("probability")
            r_reason = r.get("reason")
            r_matched = r.get("matched_bssids")
            r_vol_conf = r.get("volume_confidence")
            if r_state == STATE_OCCUPIED:
                occupied_room_ids.append(str(rid))
            if rid in expected_room_set and rid not in room_states_by_id:
                room_states_by_id[str(rid)] = r_state

            if r_state not in VALID_ROOM_STATES:
                failures.append(f"room {rid} has invalid state={r_state}")
            elif calibrated_set is None or rid in calibrated_set:
                if rid not in expected_room_set:
                    continue
                if r_state in (STATE_OCCUPIED, STATE_QUIET):
                    room_label = (
                        f"calibrated room {rid}"
                        if calibrated_set is not None
                        else f"room {rid}"
                    )
                    room_valid = True
                    if not _is_finite_number(r_prob):
                        failures.append(
                            f"{room_label} has non-numeric probability={r_prob}"
                        )
                        room_valid = False
                    elif not (0.0 <= float(r_prob) <= 1.0):
                        failures.append(
                            f"{room_label} has out-of-range probability={r_prob} "
                            f"(must be within [0.0, 1.0])"
                        )
                        room_valid = False

                    if r_reason != REASON_OK:
                        failures.append(
                            f"{room_label} in {r_state} reported reason={r_reason!r} "
                            f"(must be {REASON_OK!r})"
                        )
                        room_valid = False

                    if (
                        isinstance(r_matched, bool)
                        or not isinstance(r_matched, int)
                        or r_matched < 1
                    ):
                        failures.append(
                            f"{room_label} in {r_state} reported "
                            f"matched_bssids={r_matched!r} (must be an integer >= 1)"
                        )
                        room_valid = False

                    if not _is_finite_number(r_vol_conf):
                        failures.append(
                            f"{room_label} in {r_state} has non-numeric "
                            f"volume_confidence={r_vol_conf!r}"
                        )
                        room_valid = False
                    elif not (0.0 <= float(r_vol_conf) <= 1.0):
                        failures.append(
                            f"{room_label} in {r_state} has out-of-range "
                            f"volume_confidence={r_vol_conf!r} "
                            f"(must be within [0.0, 1.0])"
                        )
                        room_valid = False

                    if room_valid:
                        scored_calibrated_ids.add(str(rid))
                elif r_state == STATE_STANDBY:
                    room_label = (
                        f"calibrated room {rid}"
                        if calibrated_set is not None
                        else f"room {rid}"
                    )
                    if is_active_overall:
                        if calibrated_set is not None:
                            if r_reason != REASON_NO_OVERLAPPING_BSSIDS:
                                failures.append(
                                    f"calibrated room {rid} reported state={STATE_STANDBY} "
                                    f"with reason={r_reason} "
                                    f"(only {REASON_NO_OVERLAPPING_BSSIDS} is allowed)"
                                )
                        elif r_reason not in (
                            REASON_NO_OVERLAPPING_BSSIDS,
                            REASON_UNCALIBRATED,
                        ):
                            failures.append(
                                f"room {rid} reported state={STATE_STANDBY} "
                                f"with reason={r_reason!r} "
                                f"(must be {REASON_NO_OVERLAPPING_BSSIDS!r} or "
                                f"{REASON_UNCALIBRATED!r})"
                            )
                    if r_prob is not None:
                        failures.append(
                            f"{room_label} in {STATE_STANDBY} "
                            f"reported non-null probability={r_prob}"
                        )
                    if r_vol_conf is not None:
                        failures.append(
                            f"{room_label} in {STATE_STANDBY} "
                            f"reported non-null volume_confidence={r_vol_conf!r}"
                        )
                    if (
                        isinstance(r_matched, bool)
                        or not isinstance(r_matched, int)
                        or r_matched != 0
                    ):
                        failures.append(
                            f"{room_label} in {STATE_STANDBY} "
                            f"reported matched_bssids={r_matched} (must be 0)"
                        )
            elif rid in expected_room_set:
                # Enforce ZERO-MOCK: uncalibrated room must be STANDBY with null evidence
                if r_state != STATE_STANDBY:
                    failures.append(
                        f"ZERO-MOCK violation: uncalibrated room {rid} reported state={r_state}"
                    )
                if is_active_overall and r_reason != REASON_UNCALIBRATED:
                    failures.append(
                        f"ZERO-MOCK violation: uncalibrated room {rid} reported "
                        f"reason={r_reason!r} (must be {REASON_UNCALIBRATED!r})"
                    )
                if r_prob is not None:
                    failures.append(
                        f"ZERO-MOCK violation: uncalibrated room {rid} reported non-null probability={r_prob}"
                    )
                if r_vol_conf is not None:
                    failures.append(
                        f"ZERO-MOCK violation: uncalibrated room {rid} reported "
                        f"non-null volume_confidence={r_vol_conf!r}"
                    )
                if (
                    isinstance(r_matched, bool)
                    or not isinstance(r_matched, int)
                    or r_matched != 0
                ):
                    failures.append(
                        f"ZERO-MOCK violation: uncalibrated room {rid} reported "
                        f"matched_bssids={r_matched!r} (must be 0)"
                    )

        if overall_state == STATE_OCCUPIED:
            if not isinstance(active_room, str):
                failures.append(
                    f"occupancy_state overall_state={STATE_OCCUPIED} requires active_room "
                    f"to be a calibrated {STATE_OCCUPIED} room string, got {active_room!r}"
                )
            elif calibrated_set is not None and active_room not in calibrated_set:
                failures.append(
                    f"occupancy_state overall_state={STATE_OCCUPIED} active_room={active_room!r} "
                    f"is not a calibrated room"
                )
            elif active_room not in expected_room_set:
                failures.append(
                    f"occupancy_state overall_state={STATE_OCCUPIED} active_room={active_room!r} "
                    f"is not a known room"
                )
            elif room_states_by_id.get(active_room) != STATE_OCCUPIED:
                failures.append(
                    f"occupancy_state overall_state={STATE_OCCUPIED} active_room={active_room!r} "
                    f"has room state={room_states_by_id.get(active_room)} "
                    f"(must be {STATE_OCCUPIED})"
                )
        elif overall_state in (STATE_QUIET, STATE_STANDBY):
            if active_room is not None:
                failures.append(
                    f"occupancy_state overall_state={overall_state} requires active_room=None, "
                    f"got {active_room!r}"
                )
            if occupied_room_ids:
                failures.append(
                    f"occupancy_state overall_state={overall_state} contradicts "
                    f"{STATE_OCCUPIED} room(s): {occupied_room_ids}"
                )

        if is_active_overall and calibrated_set and not scored_calibrated_ids:
            failures.append(
                f"zero calibrated rooms scored ({STATE_OCCUPIED} or {STATE_QUIET}) "
                f"in occupancy_state.json"
            )

        if duplicate_ids:
            failures.append(
                f"duplicate room_id(s) in occupancy_state.json: {duplicate_ids}"
            )
        if unknown_ids:
            failures.append(
                f"unknown room_id(s) in occupancy_state.json: {unknown_ids}"
            )
        missing_ids = [rid for rid in expected_room_ids if rid not in seen_set]
        if missing_ids:
            failures.append(
                f"missing room_id(s) in occupancy_state.json: {missing_ids}"
            )

    return failures


def _normalize_link_weights(
    link_weights: Optional[Mapping[str, Any]],
) -> Dict[str, float]:
    """Normalize per-BSSID positive finite link weights (e.g. band/width weights)."""
    if not isinstance(link_weights, Mapping):
        return {}
    normalized: Dict[str, float] = {}
    for raw_b, raw_w in link_weights.items():
        bssid = normalize_bssid(raw_b)
        if not bssid or not _is_finite_number(raw_w):
            continue
        w = float(raw_w)
        if w > 0.0:
            normalized[bssid] = w
    return normalized


def _evaluate_adapter_metadata(
    adapter_metadata: Optional[Mapping[str, Any]],
) -> Tuple[bool, float, Optional[Dict[str, Dict[str, Any]]]]:
    """Extract tilt-guard status, confidence boost, and sanitized adapter summary."""
    if not isinstance(adapter_metadata, Mapping):
        return False, 0.0, None

    tilt_shifted = False
    occupied_boost = 0.0
    sanitized: Dict[str, Dict[str, Any]] = {}

    for name in ("sensor_probe", "lte_phy_tap", "rtl_sdr"):
        raw_ad = adapter_metadata.get(name)
        if not isinstance(raw_ad, Mapping):
            continue
        raw_status = raw_ad.get("status")
        status = (
            str(raw_status).strip().upper()
            if raw_status is not None and str(raw_status).strip()
            else "STANDBY"
        )
        raw_reason = raw_ad.get("reason")
        reason = (
            str(raw_reason).strip()
            if raw_reason is not None and str(raw_reason).strip()
            else None
        )
        raw_boost = raw_ad.get("confidence_boost")
        boost = (
            max(-0.5, min(0.5, float(raw_boost)))
            if _is_finite_number(raw_boost)
            else 0.0
        )

        entry: Dict[str, Any] = {
            "status": status,
            "confidence_boost": round(boost, 4),
        }
        if reason is not None:
            entry["reason"] = reason

        if name == "sensor_probe":
            stationary = raw_ad.get("stationary")
            if isinstance(stationary, bool) or stationary is None:
                entry["stationary"] = stationary
            else:
                entry["stationary"] = None
            raw_tilt = raw_ad.get("tilt_delta_deg")
            if _is_finite_number(raw_tilt):
                entry["tilt_delta_deg"] = round(float(raw_tilt), 3)
            if status == "LIVE":
                if entry["stationary"] is False:
                    tilt_shifted = True
                elif entry["stationary"] is True:
                    occupied_boost += boost
        else:
            if status == "LIVE":
                occupied_boost += boost

        sanitized[name] = entry

    return tilt_shifted, occupied_boost, (sanitized or None)


class RoomOccupancyScorer:
    """Stationary 3D room occupancy inference engine (Bayesian + cosine + Fresnel)."""

    def __init__(
        self,
        floorplan: Optional[FloorplanConfig] = None,
        calibration: Optional[Mapping[str, Any]] = None,
        config: Optional[ScorerConfig] = None,
    ) -> None:
        self.cfg = config or ScorerConfig()
        valid_calibration: Optional[Mapping[str, Any]] = (
            calibration if isinstance(calibration, Mapping) else None
        )
        if floorplan is not None:
            self.floorplan = floorplan
        else:
            self.floorplan, floorplan_valid = resolve_calibration_floorplan(
                valid_calibration
            )
            if not floorplan_valid:
                valid_calibration = None

        self.calibration: Optional[Mapping[str, Any]] = valid_calibration
        self._fresnel_matrix: Dict[str, Dict[str, float]] = (
            self.floorplan.compute_fresnel_matrix()
            if self.floorplan.ap_anchors
            else {}
        )

    def _standby_room_entry(
        self,
        room_id: str,
        reason: str,
    ) -> Dict[str, Any]:
        room = self.floorplan.get_room(room_id)
        assert room is not None
        return {
            "room_id": room.room_id,
            "name": room.name,
            "state": STATE_STANDBY,
            "reason": reason,
            "probability": None,
            "volume_confidence": None,
            "cosine_similarity": None,
            "bayesian_posterior": None,
            "fresnel_score": None,
            "matched_bssids": 0,
            "volume_m3": round(room.volume_m3, 4),
            "bounding_box_3d": room.bounding_box_3d,
        }

    def score(
        self,
        live_observations: Optional[Mapping[str, Mapping[str, Any]]],
        *,
        sample_ts: Optional[float],
        now: Optional[float] = None,
        link_weights: Optional[Mapping[str, Any]] = None,
        adapter_metadata: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Score all 8 apartment rooms from live per-BSSID RF observations.

        ``live_observations`` maps ``bssid -> {"rssi_dbm": float, "variance_dbm2": float}``
        (either field may be provided; variance defaults to 0.0 if omitted).
        Optional ``link_weights`` supplies per-BSSID positive sensitivity weights
        (e.g. 5 GHz / channel-width weights from ``room_map_state.json``).
        Optional ``adapter_metadata`` supplies multi-radio adapter status
        (``sensor_probe`` stationary tilt guard, ``lte_phy_tap`` and ``rtl_sdr``
        confidence boosts).
        """
        raw_now = time.time() if now is None else now
        safe_now = parse_finite_timestamp(raw_now)
        ts_now = safe_now if safe_now is not None else time.time()
        safe_sample_ts = parse_finite_timestamp(sample_ts)
        norm_link_weights = _normalize_link_weights(link_weights)
        tilt_shifted, occupied_conf_boost, sanitized_adapters = (
            _evaluate_adapter_metadata(adapter_metadata)
        )

        # 1. Strict ZERO-MOCK: missing or stale RF inputs -> all rooms STANDBY
        if not live_observations or safe_sample_ts is None:
            rooms_out = [
                self._standby_room_entry(r.room_id, REASON_NO_RF_INPUT)
                for r in self.floorplan.rooms
            ]
            return self._wrap_result(
                overall_state=STATE_STANDBY,
                reason=REASON_NO_RF_INPUT,
                sample_ts=safe_sample_ts,
                now=ts_now,
                rooms_out=rooms_out,
                active_room=None,
                perturbation_energy=None,
                adapters=sanitized_adapters,
            )

        max_stale_sec = parse_finite_timestamp(self.cfg.max_stale_sec)
        age_sec = (
            safe_now - safe_sample_ts
            if safe_now is not None
            else float("nan")
        )
        if (
            safe_now is None
            or safe_now <= 0.0
            or max_stale_sec is None
            or max_stale_sec <= 0.0
            or not math.isfinite(age_sec)
            or not (-max_stale_sec <= age_sec <= max_stale_sec)
        ):
            rooms_out = [
                self._standby_room_entry(r.room_id, REASON_STALE_RF_INPUT)
                for r in self.floorplan.rooms
            ]
            return self._wrap_result(
                overall_state=STATE_STANDBY,
                reason=REASON_STALE_RF_INPUT,
                sample_ts=safe_sample_ts,
                now=ts_now,
                rooms_out=rooms_out,
                active_room=None,
                perturbation_energy=None,
                adapters=sanitized_adapters,
            )

        # 1b. Strict ZERO-MOCK tilt guard: non-stationary sensor_probe -> STANDBY
        if tilt_shifted:
            rooms_out = [
                self._standby_room_entry(r.room_id, REASON_DEVICE_ORIENTATION_SHIFTED)
                for r in self.floorplan.rooms
            ]
            return self._wrap_result(
                overall_state=STATE_STANDBY,
                reason=REASON_DEVICE_ORIENTATION_SHIFTED,
                sample_ts=safe_sample_ts,
                now=ts_now,
                rooms_out=rooms_out,
                active_room=None,
                perturbation_energy=None,
                adapters=sanitized_adapters,
            )

        # 2. Strict ZERO-MOCK: missing calibration or quiet baseline -> all rooms STANDBY
        if not self.calibration or not isinstance(
            self.calibration.get("quiet_baseline"), Mapping
        ):
            rooms_out = [
                self._standby_room_entry(r.room_id, REASON_UNCALIBRATED)
                for r in self.floorplan.rooms
            ]
            return self._wrap_result(
                overall_state=STATE_STANDBY,
                reason=REASON_UNCALIBRATED,
                sample_ts=safe_sample_ts,
                now=ts_now,
                rooms_out=rooms_out,
                active_room=None,
                perturbation_energy=None,
                adapters=sanitized_adapters,
            )

        quiet_baseline = self.calibration["quiet_baseline"]
        if not quiet_baseline:
            rooms_out = [
                self._standby_room_entry(r.room_id, REASON_UNCALIBRATED)
                for r in self.floorplan.rooms
            ]
            return self._wrap_result(
                overall_state=STATE_STANDBY,
                reason=REASON_UNCALIBRATED,
                sample_ts=safe_sample_ts,
                now=ts_now,
                rooms_out=rooms_out,
                active_room=None,
                perturbation_energy=None,
                adapters=sanitized_adapters,
            )

        # 3. Compute live perturbation vector relative to quiet baseline
        live_perturbations: Dict[str, float] = {}
        for raw_bssid, obs in live_observations.items():
            bssid = normalize_bssid(raw_bssid)
            if not bssid or bssid not in quiet_baseline or not isinstance(obs, Mapping):
                continue
            parsed_q = _parse_quiet_baseline_entry(quiet_baseline[bssid])
            if parsed_q is None:
                continue
            q_mean, q_var, q_std = parsed_q

            live_rssi = obs.get("rssi_dbm", obs.get("rssi"))
            live_var = obs.get("variance_dbm2", obs.get("variance"))
            if live_rssi is None and live_var is None:
                continue
            if live_rssi is not None and not is_valid_rssi(live_rssi):
                continue
            if live_var is not None and not is_valid_variance(live_var):
                continue
            live_perturbations[bssid] = compute_bssid_perturbation(
                live_rssi_dbm=float(live_rssi) if live_rssi is not None else None,
                live_variance_dbm2=float(live_var) if live_var is not None else 0.0,
                quiet_mean_dbm=q_mean,
                quiet_variance_dbm2=q_var,
                quiet_std_dbm=q_std,
                min_std_dbm=self.cfg.min_std_dbm,
            )

        calibrated_rooms_map = self.calibration.get("rooms") or {}
        if not isinstance(calibrated_rooms_map, Mapping):
            calibrated_rooms_map = {}

        # 4. Prepare per-room candidate vectors and identify uncalibrated/standby rooms
        standby_reasons: Dict[str, str] = {}
        room_vectors: Dict[str, Dict[str, float]] = {}
        room_weights: Dict[str, Dict[str, float]] = {}
        room_fresnel_scores: Dict[str, float] = {}
        room_sample_counts: Dict[str, int] = {}
        room_total_profile_bssids: Dict[str, int] = {}

        quiet_baseline_epoch = self.calibration.get("quiet_baseline_epoch")
        expected_tablet_anchor = self.floorplan.tablet_anchor.to_dict()
        expected_ceiling_z_m = self.floorplan.ceiling_z_m

        for room in self.floorplan.rooms:
            rid = room.room_id
            prof = calibrated_rooms_map.get(rid)
            if not is_room_calibrated(
                prof,
                quiet_baseline,
                min_samples=self.cfg.min_calibration_samples,
                quiet_baseline_epoch=quiet_baseline_epoch,
                expected_tablet_anchor=expected_tablet_anchor,
                expected_ceiling_z_m=expected_ceiling_z_m,
            ):
                standby_reasons[rid] = REASON_UNCALIBRATED
                continue
            assert isinstance(prof, Mapping)
            sample_count = int(prof["sample_count"])
            bssid_profs = prof["bssid_profiles"]

            overlap: Dict[str, float] = {}
            for b, p in bssid_profs.items():
                if b not in live_perturbations:
                    continue
                pert = _parse_room_bssid_perturbation(p)
                if pert is None:
                    continue
                overlap[b] = pert
            if not overlap:
                standby_reasons[rid] = REASON_NO_OVERLAPPING_BSSIDS
                continue

            room_vectors[rid] = overlap
            room_sample_counts[rid] = sample_count
            room_total_profile_bssids[rid] = len(bssid_profs)

            # Build per-BSSID Fresnel + external link weights (e.g. band/width weights)
            f_row = self._fresnel_matrix.get(rid) or {}
            w_map: Dict[str, float] = {}
            f_vals: List[float] = []
            for b in overlap:
                fw = float(f_row.get(b, 0.0))
                w_map[b] = (1.0 + self.cfg.fresnel_alpha * fw) * norm_link_weights.get(
                    b, 1.0
                )
                if b in f_row:
                    f_vals.append(fw)
            room_weights[rid] = w_map
            room_fresnel_scores[rid] = (
                round(sum(f_vals) / len(f_vals), 4) if f_vals else 0.0
            )

        if not room_vectors:
            rooms_out = [
                self._standby_room_entry(
                    r.room_id, standby_reasons.get(r.room_id, REASON_UNCALIBRATED)
                )
                for r in self.floorplan.rooms
            ]
            overall_reason = (
                REASON_NO_OVERLAPPING_BSSIDS
                if any(
                    v == REASON_NO_OVERLAPPING_BSSIDS
                    for v in standby_reasons.values()
                )
                else REASON_UNCALIBRATED
            )
            return self._wrap_result(
                overall_state=STATE_STANDBY,
                reason=overall_reason,
                sample_ts=safe_sample_ts,
                now=ts_now,
                rooms_out=rooms_out,
                active_room=None,
                perturbation_energy=0.0 if live_perturbations else None,
                adapters=sanitized_adapters,
            )

        # 5. Compute perturbation energy, Bayesian posteriors, and cosine similarities
        if norm_link_weights:
            weight_sum = sum(
                norm_link_weights.get(b, 1.0) for b in live_perturbations
            )
            energy = math.sqrt(
                sum(
                    norm_link_weights.get(b, 1.0) * v * v
                    for b, v in live_perturbations.items()
                )
                / max(1e-6, weight_sum)
            )
        else:
            energy = math.sqrt(
                sum(v * v for v in live_perturbations.values())
                / max(1, len(live_perturbations))
            )
        is_quiet_scene = energy < self.cfg.quiet_energy_threshold

        all_candidate_bssids = sorted(
            {b for vec in room_vectors.values() for b in vec}
        )
        num_candidate_bssids = max(1, len(all_candidate_bssids))
        log_likelihoods: Dict[str, float] = {}
        cosine_scores: Dict[str, float] = {}

        for rid, r_vec in room_vectors.items():
            w_map = room_weights[rid]
            if norm_link_weights:
                w_map = {
                    b: w_map.get(b, norm_link_weights.get(b, 1.0))
                    for b in all_candidate_bssids
                }
            cosine_scores[rid] = _weighted_cosine_similarity(
                live_perturbations, r_vec, all_candidate_bssids, w_map
            )
            ll = _room_log_likelihood(
                live_perturbations,
                r_vec,
                all_candidate_bssids,
                w_map,
                sigma=self.cfg.min_perturbation_std,
            )
            # Normalize by shared candidate BSSID count so rooms and quiet compare fairly
            log_likelihoods[rid] = ll / num_candidate_bssids

        # Quiet hypothesis log-likelihood on shared BSSIDs
        quiet_weights = {
            b: norm_link_weights.get(b, 1.0) for b in all_candidate_bssids
        }
        quiet_ll = _quiet_log_likelihood(
            live_perturbations,
            all_candidate_bssids,
            quiet_weights,
            sigma=self.cfg.min_perturbation_std,
        ) / num_candidate_bssids
        log_likelihoods["__quiet__"] = quiet_ll

        posteriors = _softmax(log_likelihoods)

        # Blend Bayesian posterior with normalized cosine affinity (gated by non-quiet posterior)
        non_quiet_mass = max(0.0, 1.0 - posteriors.get("__quiet__", 0.0))
        cos_sum = sum(cosine_scores.values())
        blended_probs: Dict[str, float] = {}
        for rid in room_vectors:
            bayes_p = posteriors.get(rid, 0.0)
            cos_p = (
                (cosine_scores[rid] / cos_sum) * non_quiet_mass
                if cos_sum > 1e-12
                else 0.0
            )
            prob = (
                self.cfg.bayes_weight * bayes_p
                + self.cfg.cosine_weight * cos_p
            )
            if is_quiet_scene:
                prob *= min(1.0, energy / max(1e-6, self.cfg.quiet_energy_threshold))
            blended_probs[rid] = round(max(0.0, min(1.0, prob)), 4)

        sorted_probs = sorted(blended_probs.values(), reverse=True)
        top_prob = sorted_probs[0] if sorted_probs else 0.0
        runner_up = sorted_probs[1] if len(sorted_probs) > 1 else 0.0
        margin = max(0.0, top_prob - runner_up)

        rooms_out: List[Dict[str, Any]] = []
        active_room: Optional[str] = None
        best_occupied_prob = -1.0

        for room in self.floorplan.rooms:
            rid = room.room_id
            if rid in standby_reasons:
                rooms_out.append(self._standby_room_entry(rid, standby_reasons[rid]))
                continue

            prob = blended_probs[rid]
            cos_sim = round(cosine_scores[rid], 4)
            bayes_p = round(posteriors.get(rid, 0.0), 4)
            fresnel_s = room_fresnel_scores[rid]
            matched = len(room_vectors[rid])
            total_prof = max(1, room_total_profile_bssids[rid])
            coverage = matched / total_prof
            maturity = min(
                1.0,
                room_sample_counts[rid] / max(1, self.cfg.target_calibration_samples),
            )
            fresnel_factor = (
                0.5 + 0.5 * fresnel_s if self.floorplan.ap_anchors else 0.75
            )
            if not is_quiet_scene and prob >= self.cfg.occupied_prob_threshold:
                state = STATE_OCCUPIED
                if prob > best_occupied_prob:
                    best_occupied_prob = prob
                    active_room = rid
            else:
                state = STATE_QUIET

            # 3D bounding-volume confidence combines BSSID coverage, calibration maturity,
            # Fresnel 3D volume intersection, posterior separation margin, and optional
            # multi-radio adapter confidence boosts when Wi-Fi sees occupancy.
            vol_conf = (
                0.40 * coverage
                + 0.25 * maturity
                + 0.20 * fresnel_factor
                + 0.15 * min(1.0, margin + (0.5 if is_quiet_scene else 0.0))
            )
            if state == STATE_OCCUPIED and occupied_conf_boost != 0.0:
                vol_conf += occupied_conf_boost
            vol_conf = round(max(0.0, min(1.0, vol_conf)), 4)

            rooms_out.append(
                {
                    "room_id": room.room_id,
                    "name": room.name,
                    "state": state,
                    "reason": REASON_OK,
                    "probability": prob,
                    "volume_confidence": vol_conf,
                    "cosine_similarity": cos_sim,
                    "bayesian_posterior": bayes_p,
                    "fresnel_score": fresnel_s if self.floorplan.ap_anchors else None,
                    "matched_bssids": matched,
                    "volume_m3": round(room.volume_m3, 4),
                    "bounding_box_3d": room.bounding_box_3d,
                }
            )

        overall_state = STATE_OCCUPIED if active_room is not None else STATE_QUIET
        return self._wrap_result(
            overall_state=overall_state,
            reason=REASON_OK,
            sample_ts=safe_sample_ts,
            now=ts_now,
            rooms_out=rooms_out,
            active_room=active_room,
            perturbation_energy=round(energy, 4),
            adapters=sanitized_adapters,
        )

    def _wrap_result(
        self,
        *,
        overall_state: str,
        reason: str,
        sample_ts: Optional[float],
        now: float,
        rooms_out: List[Dict[str, Any]],
        active_room: Optional[str],
        perturbation_energy: Optional[float],
        adapters: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "ts": round(now, 3),
            "ts_utc": utc_iso(now),
            "sample_ts": round(sample_ts, 3) if sample_ts is not None else None,
            "overall_state": overall_state,
            "reason": reason,
            "active_room": active_room,
            "perturbation_energy": perturbation_energy,
            "floorplan_rev": self.floorplan.plan_rev,
            "ceiling_z_m": self.floorplan.ceiling_z_m,
            "tablet_anchor": self.floorplan.tablet_anchor.to_dict(),
            "rooms": rooms_out,
        }
        if adapters is not None:
            result["adapters"] = adapters
        return result
