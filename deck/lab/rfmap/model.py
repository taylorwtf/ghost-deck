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
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from deck.lab.rfmap import (
    DEFAULT_CALIBRATION_PATH,
    REASON_NO_OVERLAPPING_BSSIDS,
    REASON_NO_RF_INPUT,
    REASON_OK,
    REASON_STALE_RF_INPUT,
    REASON_UNCALIBRATED,
    STATE_OCCUPIED,
    STATE_QUIET,
    STATE_STANDBY,
)
from deck.lab.rfmap.floorplan import APAnchor, FloorplanConfig
from deck.lab.runtime import load_json_opt, utc_iso, write_json_atomic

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


def is_valid_rssi(value: Any) -> bool:
    """Return True if value is a physically plausible Wi-Fi RSSI in dBm."""
    if value is None or isinstance(value, bool):
        return False
    try:
        v = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(v) and MIN_VALID_RSSI_DBM <= v <= MAX_VALID_RSSI_DBM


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


FeatureVec = Tuple[float, float]


def _as_channels(value: Union[float, FeatureVec]) -> FeatureVec:
    """Normalize a scalar or 2-channel perturbation value to ``(delta_z, var_z)``."""
    if isinstance(value, tuple) and len(value) == 2:
        return float(value[0]), float(value[1])
    return float(value), 0.0


def _channel_magnitude(value: Union[float, FeatureVec]) -> float:
    """Return Euclidean magnitude ``hypot(delta_z, var_z)`` of a perturbation feature."""
    d, v = _as_channels(value)
    return math.hypot(d, v)


def _finite_float_opt(value: Any) -> Optional[float]:
    """Convert ``value`` to a finite float, rejecting booleans and NaN/Inf."""
    if value is None or isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def compute_bssid_perturbation_channels(
    *,
    live_rssi_dbm: Optional[float],
    live_variance_dbm2: Optional[float],
    quiet_mean_dbm: float,
    quiet_variance_dbm2: float,
    quiet_std_dbm: float,
    min_std_dbm: float = DEFAULT_MIN_STD_DBM,
) -> FeatureVec:
    """Compute signed RSSI delta and excess multipath variance channels for one BSSID.

    Returns ``(delta_term, var_term)`` where:
    - ``delta_term = (live_rssi_dbm - quiet_mean_dbm) / eff_std`` (signed)
    - ``var_term = sqrt(max(0, live_var - quiet_var)) / eff_std`` (non-negative)
    """
    eff_std = max(float(quiet_std_dbm), float(min_std_dbm))
    delta_term = 0.0
    if live_rssi_dbm is not None and is_valid_rssi(live_rssi_dbm):
        delta_term = (float(live_rssi_dbm) - float(quiet_mean_dbm)) / eff_std

    var_term = 0.0
    live_var_f = _finite_float_opt(live_variance_dbm2)
    if live_var_f is not None:
        excess_var = max(0.0, live_var_f - float(quiet_variance_dbm2))
        var_term = math.sqrt(excess_var) / eff_std

    return round(delta_term, 6), round(var_term, 6)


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
    delta_term, var_term = compute_bssid_perturbation_channels(
        live_rssi_dbm=live_rssi_dbm,
        live_variance_dbm2=live_variance_dbm2,
        quiet_mean_dbm=quiet_mean_dbm,
        quiet_variance_dbm2=quiet_variance_dbm2,
        quiet_std_dbm=quiet_std_dbm,
        min_std_dbm=min_std_dbm,
    )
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


def build_room_profile(
    room_id: str,
    frames: Sequence[Mapping[str, Any]],
    quiet_baseline: Mapping[str, Mapping[str, Any]],
    *,
    min_samples: int = DEFAULT_MIN_CALIBRATION_SAMPLES,
    recorded_utc: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a calibrated per-BSSID multipath perturbation profile for ``room_id``."""
    series = extract_bssid_series(frames)
    bssid_profiles: Dict[str, Dict[str, Any]] = {}
    max_samples = 0

    for bssid, vals in sorted(series.items()):
        if len(vals) < min_samples:
            continue
        if bssid not in quiet_baseline:
            continue
        q = quiet_baseline[bssid]
        q_mean = float(q["mean_rssi_dbm"])
        q_var = float(q["variance_dbm2"])
        q_std = float(q.get("std_dbm", math.sqrt(max(0.0, q_var))))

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
    return {
        "room_id": room_id,
        "calibrated": calibrated,
        "sample_count": max_samples,
        "recorded_utc": recorded_utc or utc_iso(),
        "bssid_profiles": bssid_profiles,
    }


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

    def __init__(self, path: Union[str, Path] = DEFAULT_CALIBRATION_PATH) -> None:
        self.path = Path(path)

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


def _weighted_cosine_similarity(
    live_vec: Mapping[str, Union[float, FeatureVec]],
    room_vec: Mapping[str, Union[float, FeatureVec]],
    weights: Mapping[str, float],
) -> float:
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for bssid, lv in live_vec.items():
        if bssid not in room_vec:
            continue
        ld, lvar = _as_channels(lv)
        rd, rvar = _as_channels(room_vec[bssid])
        w = max(1e-6, float(weights.get(bssid, 1.0)))
        dot += w * (ld * rd + lvar * rvar)
        norm_a += w * (ld * ld + lvar * lvar)
        norm_b += w * (rd * rd + rvar * rvar)
    if norm_a <= 1e-12 or norm_b <= 1e-12:
        return 0.0
    return max(0.0, min(1.0, dot / math.sqrt(norm_a * norm_b)))


def _room_log_likelihood(
    live_vec: Mapping[str, Union[float, FeatureVec]],
    room_vec: Mapping[str, Union[float, FeatureVec]],
    weights: Mapping[str, float],
    sigma: float,
) -> float:
    inv_2var = 0.5 / max(1e-6, sigma * sigma)
    total = 0.0
    for bssid, lv in live_vec.items():
        if bssid not in room_vec:
            continue
        ld, lvar = _as_channels(lv)
        rd, rvar = _as_channels(room_vec[bssid])
        w = max(1e-6, float(weights.get(bssid, 1.0)))
        diff_d = ld - rd
        diff_v = lvar - rvar
        total -= w * (diff_d * diff_d + diff_v * diff_v) * inv_2var
    return total


def _quiet_log_likelihood(
    live_vec: Mapping[str, Union[float, FeatureVec]],
    bssids: Sequence[str],
    weights: Mapping[str, float],
    sigma: float,
) -> float:
    inv_2var = 0.5 / max(1e-6, sigma * sigma)
    total = 0.0
    for bssid in bssids:
        ld, lvar = _as_channels(live_vec.get(bssid, (0.0, 0.0)))
        w = max(1e-6, float(weights.get(bssid, 1.0)))
        total -= w * (ld * ld + lvar * lvar) * inv_2var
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


class RoomOccupancyScorer:
    """Stationary 3D room occupancy inference engine (Bayesian + cosine + Fresnel)."""

    def __init__(
        self,
        floorplan: Optional[FloorplanConfig] = None,
        calibration: Optional[Mapping[str, Any]] = None,
        config: Optional[ScorerConfig] = None,
    ) -> None:
        self.cfg = config or ScorerConfig()
        if floorplan is not None:
            self.floorplan = floorplan
        elif calibration and isinstance(calibration.get("floorplan"), Mapping):
            self.floorplan = FloorplanConfig.from_dict(calibration["floorplan"])
        else:
            self.floorplan = FloorplanConfig.default()

        self.calibration: Optional[Mapping[str, Any]] = calibration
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
    ) -> Dict[str, Any]:
        """Score all 8 apartment rooms from live per-BSSID RF observations.

        ``live_observations`` maps ``bssid -> {"rssi_dbm": float, "variance_dbm2": float}``
        (either field may be provided; variance defaults to 0.0 if omitted).
        """
        now_invalid = False
        if now is None:
            ts_now = time.time()
        else:
            parsed_now = _finite_float_opt(now)
            if parsed_now is None:
                now_invalid = True
                ts_now = time.time()
            else:
                ts_now = parsed_now

        parsed_sample_ts = _finite_float_opt(sample_ts)
        sample_ts_invalid = sample_ts is not None and parsed_sample_ts is None

        # 1. Strict ZERO-MOCK: missing, non-finite, or stale RF inputs -> all rooms STANDBY
        if not live_observations or sample_ts is None:
            rooms_out = [
                self._standby_room_entry(r.room_id, REASON_NO_RF_INPUT)
                for r in self.floorplan.rooms
            ]
            return self._wrap_result(
                overall_state=STATE_STANDBY,
                reason=REASON_NO_RF_INPUT,
                sample_ts=parsed_sample_ts,
                now=ts_now,
                rooms_out=rooms_out,
                active_room=None,
                perturbation_energy=None,
            )

        if sample_ts_invalid or now_invalid:
            rooms_out = [
                self._standby_room_entry(r.room_id, REASON_STALE_RF_INPUT)
                for r in self.floorplan.rooms
            ]
            return self._wrap_result(
                overall_state=STATE_STANDBY,
                reason=REASON_STALE_RF_INPUT,
                sample_ts=None,
                now=ts_now,
                rooms_out=rooms_out,
                active_room=None,
                perturbation_energy=None,
            )

        assert parsed_sample_ts is not None
        age_sec = ts_now - parsed_sample_ts
        if (
            not math.isfinite(age_sec)
            or age_sec > self.cfg.max_stale_sec
            or age_sec < -self.cfg.max_stale_sec
        ):
            rooms_out = [
                self._standby_room_entry(r.room_id, REASON_STALE_RF_INPUT)
                for r in self.floorplan.rooms
            ]
            return self._wrap_result(
                overall_state=STATE_STANDBY,
                reason=REASON_STALE_RF_INPUT,
                sample_ts=parsed_sample_ts,
                now=ts_now,
                rooms_out=rooms_out,
                active_room=None,
                perturbation_energy=None,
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
                sample_ts=float(sample_ts),
                now=ts_now,
                rooms_out=rooms_out,
                active_room=None,
                perturbation_energy=None,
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
                sample_ts=float(sample_ts),
                now=ts_now,
                rooms_out=rooms_out,
                active_room=None,
                perturbation_energy=None,
            )

        # 3. Compute live two-channel perturbation vector relative to quiet baseline
        live_perturbations: Dict[str, FeatureVec] = {}
        for raw_bssid, obs in live_observations.items():
            bssid = normalize_bssid(raw_bssid)
            if not bssid or bssid not in quiet_baseline or not isinstance(obs, Mapping):
                continue
            q = quiet_baseline[bssid]
            live_rssi = obs.get("rssi_dbm", obs.get("rssi"))
            live_var = obs.get("variance_dbm2", obs.get("variance"))
            if live_rssi is None and live_var is None:
                continue
            if live_rssi is not None and not is_valid_rssi(live_rssi):
                continue
            q_mean = float(q["mean_rssi_dbm"])
            q_var = float(q.get("variance_dbm2", 0.0))
            q_std = float(q.get("std_dbm", math.sqrt(max(0.0, q_var))))
            live_perturbations[bssid] = compute_bssid_perturbation_channels(
                live_rssi_dbm=float(live_rssi) if live_rssi is not None else None,
                live_variance_dbm2=_finite_float_opt(live_var)
                if live_var is not None
                else 0.0,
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
        room_vectors: Dict[str, Dict[str, FeatureVec]] = {}
        room_weights: Dict[str, Dict[str, float]] = {}
        room_fresnel_scores: Dict[str, float] = {}
        room_sample_counts: Dict[str, int] = {}
        room_total_profile_bssids: Dict[str, int] = {}

        for room in self.floorplan.rooms:
            rid = room.room_id
            prof = calibrated_rooms_map.get(rid)
            if not isinstance(prof, Mapping) or not prof.get("calibrated"):
                standby_reasons[rid] = REASON_UNCALIBRATED
                continue
            sample_count = int(prof.get("sample_count") or 0)
            bssid_profs = prof.get("bssid_profiles")
            if (
                sample_count < self.cfg.min_calibration_samples
                or not isinstance(bssid_profs, Mapping)
                or not bssid_profs
            ):
                standby_reasons[rid] = REASON_UNCALIBRATED
                continue

            overlap: Dict[str, FeatureVec] = {}
            for b, p in bssid_profs.items():
                if b not in live_perturbations or not isinstance(p, Mapping):
                    continue
                q = quiet_baseline[b]
                q_mean = float(q["mean_rssi_dbm"])
                q_var = float(q.get("variance_dbm2", 0.0))
                q_std = float(q.get("std_dbm", math.sqrt(max(0.0, q_var))))
                eff_std = max(q_std, float(self.cfg.min_std_dbm))

                delta_rssi = _finite_float_opt(p.get("delta_rssi_dbm"))
                if delta_rssi is None:
                    mean_rssi = p.get("mean_rssi_dbm")
                    if mean_rssi is not None and is_valid_rssi(mean_rssi):
                        delta_rssi = float(mean_rssi) - q_mean

                if delta_rssi is not None:
                    delta_z = round(delta_rssi / eff_std, 6)
                    prof_var = _finite_float_opt(p.get("variance_dbm2"))
                    if prof_var is not None:
                        excess_var = max(0.0, prof_var - q_var)
                        var_z = round(math.sqrt(excess_var) / eff_std, 6)
                    else:
                        var_z = 0.0
                    overlap[b] = (delta_z, var_z)
                else:
                    # Legacy profile fallback when signed delta_rssi_dbm is omitted
                    raw_score = _finite_float_opt(p.get("perturbation_score"))
                    overlap[b] = (round(raw_score, 6) if raw_score is not None else 0.0, 0.0)

            if not overlap:
                standby_reasons[rid] = REASON_NO_OVERLAPPING_BSSIDS
                continue

            room_vectors[rid] = overlap
            room_sample_counts[rid] = sample_count
            room_total_profile_bssids[rid] = len(bssid_profs)

            # Build per-BSSID Fresnel weights if AP anchors are configured
            f_row = self._fresnel_matrix.get(rid) or {}
            w_map: Dict[str, float] = {}
            f_vals: List[float] = []
            for b in overlap:
                fw = float(f_row.get(b, 0.0))
                w_map[b] = 1.0 + self.cfg.fresnel_alpha * fw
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
                sample_ts=float(sample_ts),
                now=ts_now,
                rooms_out=rooms_out,
                active_room=None,
                perturbation_energy=0.0 if live_perturbations else None,
            )

        # 5. Compute salience-weighted perturbation energy, Bayesian posteriors, and cosine similarities
        all_candidate_bssids = sorted(
            {b for vec in room_vectors.values() for b in vec}
        )
        bssid_salience: Dict[str, float] = {}
        for b in all_candidate_bssids:
            bssid_salience[b] = max(
                _channel_magnitude(vec[b])
                for vec in room_vectors.values()
                if b in vec
            )
        total_salience = sum(bssid_salience.values())
        if total_salience > 1e-12:
            weighted_sq_sum = 0.0
            for b in all_candidate_bssids:
                ld, lvar = live_perturbations[b]
                weighted_sq_sum += bssid_salience[b] * (ld * ld + lvar * lvar)
            energy = math.sqrt(weighted_sq_sum / total_salience)
        else:
            sq_sum = 0.0
            for b in all_candidate_bssids:
                ld, lvar = live_perturbations[b]
                sq_sum += ld * ld + lvar * lvar
            energy = math.sqrt(sq_sum / max(1, len(all_candidate_bssids)))
        is_quiet_scene = energy < self.cfg.quiet_energy_threshold

        log_likelihoods: Dict[str, float] = {}
        cosine_scores: Dict[str, float] = {}

        for rid, r_vec in room_vectors.items():
            w_map = room_weights[rid]
            cosine_scores[rid] = _weighted_cosine_similarity(
                live_perturbations, r_vec, w_map
            )
            ll = _room_log_likelihood(
                live_perturbations,
                r_vec,
                w_map,
                sigma=self.cfg.min_perturbation_std,
            )
            # Normalize by total BSSID weight sum so Fresnel/PHY weights never penalize rooms
            w_sum = max(
                1e-6,
                sum(max(1e-6, float(w_map.get(b, 1.0))) for b in r_vec),
            )
            log_likelihoods[rid] = ll / w_sum

        # Quiet hypothesis log-likelihood on shared BSSIDs
        quiet_weights = {b: 1.0 for b in all_candidate_bssids}
        quiet_w_sum = max(1e-6, sum(quiet_weights.values()))
        quiet_ll = (
            _quiet_log_likelihood(
                live_perturbations,
                all_candidate_bssids,
                quiet_weights,
                sigma=self.cfg.min_perturbation_std,
            )
            / quiet_w_sum
        )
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
            # 3D bounding-volume confidence combines BSSID coverage, calibration maturity,
            # Fresnel 3D volume intersection, and posterior separation margin.
            vol_conf = (
                0.40 * coverage
                + 0.25 * maturity
                + 0.20 * fresnel_factor
                + 0.15 * min(1.0, margin + (0.5 if is_quiet_scene else 0.0))
            )
            vol_conf = round(max(0.0, min(1.0, vol_conf)), 4)

            if not is_quiet_scene and prob >= self.cfg.occupied_prob_threshold:
                state = STATE_OCCUPIED
                if prob > best_occupied_prob:
                    best_occupied_prob = prob
                    active_room = rid
            else:
                state = STATE_QUIET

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
            sample_ts=float(sample_ts),
            now=ts_now,
            rooms_out=rooms_out,
            active_room=active_room,
            perturbation_energy=round(energy, 4),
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
    ) -> Dict[str, Any]:
        safe_now = now if math.isfinite(now) else time.time()
        safe_sample_ts = (
            round(sample_ts, 3)
            if (sample_ts is not None and math.isfinite(sample_ts))
            else None
        )
        safe_energy = (
            perturbation_energy
            if (perturbation_energy is not None and math.isfinite(perturbation_energy))
            else None
        )
        return {
            "schema_version": SCHEMA_VERSION,
            "ts": round(safe_now, 3),
            "ts_utc": utc_iso(safe_now),
            "sample_ts": safe_sample_ts,
            "overall_state": overall_state,
            "reason": reason,
            "active_room": active_room,
            "perturbation_energy": safe_energy,
            "floorplan_rev": self.floorplan.plan_rev,
            "ceiling_z_m": self.floorplan.ceiling_z_m,
            "tablet_anchor": self.floorplan.tablet_anchor.to_dict(),
            "rooms": rooms_out,
        }
