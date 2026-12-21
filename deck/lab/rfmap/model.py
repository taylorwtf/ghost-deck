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
    REASON_TILT_GUARD,
    REASON_UNCALIBRATED,
    STATE_OCCUPIED,
    STATE_QUIET,
    STATE_STANDBY,
)
from deck.lab.rfmap.adapters import (
    BAND_WEIGHT_UNKNOWN,
    DEFAULT_MAX_TILT_DELTA_DEG,
    classify_band,
    compute_link_weight,
    parse_channel_width_mhz,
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
    if live_variance_dbm2 is not None and math.isfinite(float(live_variance_dbm2)):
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
        elif isinstance(frame.get("bssid_vectors"), Sequence):
            for entry in frame["bssid_vectors"]:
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
    max_tilt_delta_deg: float = DEFAULT_MAX_TILT_DELTA_DEG


def _weighted_cosine_similarity(
    live_vec: Mapping[str, float],
    room_vec: Mapping[str, float],
    weights: Mapping[str, float],
) -> float:
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for bssid, lv in live_vec.items():
        if bssid not in room_vec:
            continue
        rv = room_vec[bssid]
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
    weights: Mapping[str, float],
    sigma: float,
) -> float:
    inv_2var = 0.5 / max(1e-6, sigma * sigma)
    total = 0.0
    for bssid, lv in live_vec.items():
        if bssid not in room_vec:
            continue
        rv = room_vec[bssid]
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

    @staticmethod
    def _adapter_summary(
        lte_adapter: Optional[Mapping[str, Any]],
        rtl_adapter: Optional[Mapping[str, Any]],
        sensor_adapter: Optional[Mapping[str, Any]],
        phy_count: int = 0,
    ) -> Dict[str, Any]:
        def _norm(name: str, ad: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
            if isinstance(ad, Mapping):
                return dict(ad)
            return {
                "adapter": name,
                "status": STATE_STANDBY,
                "reason": f"{name.upper()}_UNPROVIDED",
                "confidence_boost": 0.0,
            }

        return {
            "wifi_phy_probe": {
                "status": "LIVE" if phy_count > 0 else STATE_STANDBY,
                "bssid_count": phy_count,
            },
            "lte_phy_tap": _norm("lte_phy_tap", lte_adapter),
            "rtl_sdr": _norm("rtl_sdr", rtl_adapter),
            "sensor_probe": _norm("sensor_probe", sensor_adapter),
        }

    @staticmethod
    def _bounded_adapter_boost(
        adapter: Optional[Mapping[str, Any]],
        *,
        max_boost: float,
        require_perturbed: bool = True,
    ) -> float:
        if not isinstance(adapter, Mapping):
            return 0.0
        if str(adapter.get("status", "")).upper() != "LIVE":
            return 0.0
        if require_perturbed and not adapter.get("perturbed"):
            return 0.0
        raw = adapter.get("confidence_boost", 0.0)
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return 0.0
        if not math.isfinite(val):
            return 0.0
        return max(0.0, min(float(max_boost), val))

    def _is_tilt_guard_triggered(
        self,
        sensor_adapter: Optional[Mapping[str, Any]],
    ) -> Tuple[bool, Optional[float]]:
        if not isinstance(sensor_adapter, Mapping):
            return False, None
        if str(sensor_adapter.get("status", "")).upper() != "LIVE":
            return False, None
        raw_delta = sensor_adapter.get("tilt_delta_deg")
        tilt_delta: Optional[float] = None
        if raw_delta is not None and not isinstance(raw_delta, bool):
            try:
                val = float(raw_delta)
                if math.isfinite(val):
                    tilt_delta = val
            except (TypeError, ValueError):
                tilt_delta = None
        if sensor_adapter.get("stationary") is False:
            return True, tilt_delta
        if tilt_delta is not None and tilt_delta > float(self.cfg.max_tilt_delta_deg):
            return True, tilt_delta
        return False, tilt_delta

    def score(
        self,
        live_observations: Optional[Mapping[str, Mapping[str, Any]]],
        *,
        sample_ts: Optional[float],
        now: Optional[float] = None,
        phy_metadata: Optional[Mapping[str, Mapping[str, Any]]] = None,
        lte_adapter: Optional[Mapping[str, Any]] = None,
        rtl_adapter: Optional[Mapping[str, Any]] = None,
        sensor_adapter: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Score all 8 apartment rooms from live per-BSSID RF observations.

        ``live_observations`` maps ``bssid -> {"rssi_dbm": float, "variance_dbm2": float}``
        (either field may be provided; variance defaults to 0.0 if omitted).
        Optional ``phy_metadata``, ``lte_adapter``, ``rtl_adapter``, and
        ``sensor_adapter`` apply band/channel-width weights, bounded multi-radio
        confidence adjustments, and stationary tilt-guard protection.
        """
        ts_now = time.time() if now is None else float(now)
        norm_phy: Dict[str, Mapping[str, Any]] = {}
        if isinstance(phy_metadata, Mapping):
            for raw_b, rec in phy_metadata.items():
                nb = normalize_bssid(raw_b)
                if nb and isinstance(rec, Mapping):
                    norm_phy[nb] = rec
        adapters_summary = self._adapter_summary(
            lte_adapter, rtl_adapter, sensor_adapter, phy_count=len(norm_phy)
        )

        # 1. Strict ZERO-MOCK: missing or stale RF inputs -> all rooms STANDBY
        if not live_observations or sample_ts is None:
            rooms_out = [
                self._standby_room_entry(r.room_id, REASON_NO_RF_INPUT)
                for r in self.floorplan.rooms
            ]
            return self._wrap_result(
                overall_state=STATE_STANDBY,
                reason=REASON_NO_RF_INPUT,
                sample_ts=sample_ts,
                now=ts_now,
                rooms_out=rooms_out,
                active_room=None,
                perturbation_energy=None,
                adapters=adapters_summary,
            )

        age_sec = ts_now - float(sample_ts)
        if age_sec > self.cfg.max_stale_sec or age_sec < -self.cfg.max_stale_sec:
            rooms_out = [
                self._standby_room_entry(r.room_id, REASON_STALE_RF_INPUT)
                for r in self.floorplan.rooms
            ]
            return self._wrap_result(
                overall_state=STATE_STANDBY,
                reason=REASON_STALE_RF_INPUT,
                sample_ts=float(sample_ts),
                now=ts_now,
                rooms_out=rooms_out,
                active_room=None,
                perturbation_energy=None,
                adapters=adapters_summary,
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
                adapters=adapters_summary,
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
                adapters=adapters_summary,
            )

        # 2b. Stationary tilt guard: if tablet tilted beyond threshold, transition to STANDBY
        tilt_triggered, _tilt_delta = self._is_tilt_guard_triggered(sensor_adapter)
        if tilt_triggered:
            rooms_out = [
                self._standby_room_entry(r.room_id, REASON_TILT_GUARD)
                for r in self.floorplan.rooms
            ]
            return self._wrap_result(
                overall_state=STATE_STANDBY,
                reason=REASON_TILT_GUARD,
                sample_ts=float(sample_ts),
                now=ts_now,
                rooms_out=rooms_out,
                active_room=None,
                perturbation_energy=None,
                adapters=adapters_summary,
            )

        # 3. Compute live perturbation vector relative to quiet baseline & resolve PHY weights
        live_perturbations: Dict[str, float] = {}
        raw_phy_info: Dict[str, Tuple[Optional[str], Any]] = {}
        any_phy_info = False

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
            live_perturbations[bssid] = compute_bssid_perturbation(
                live_rssi_dbm=float(live_rssi) if live_rssi is not None else None,
                live_variance_dbm2=float(live_var) if live_var is not None else 0.0,
                quiet_mean_dbm=q_mean,
                quiet_variance_dbm2=q_var,
                quiet_std_dbm=q_std,
                min_std_dbm=self.cfg.min_std_dbm,
            )

            phy_rec = norm_phy.get(bssid, {})
            ap_rec = self.floorplan.ap_anchors.get(bssid)
            freq_mhz = (
                phy_rec.get("freq_mhz")
                or obs.get("freq_mhz")
                or (ap_rec.freq_mhz if ap_rec is not None else None)
            )
            band = phy_rec.get("band") or obs.get("band") or classify_band(freq_mhz)
            channel_width = (
                phy_rec.get("channel_width")
                if phy_rec.get("channel_width") is not None
                else (
                    phy_rec.get("width_mhz")
                    if phy_rec.get("width_mhz") is not None
                    else (
                        obs.get("channel_width")
                        if obs.get("channel_width") is not None
                        else obs.get("width_mhz")
                    )
                )
            )
            if band is not None or parse_channel_width_mhz(channel_width) is not None:
                any_phy_info = True
            raw_phy_info[bssid] = (band, channel_width)

        bssid_phy_weights: Dict[str, float] = {}
        for bssid, (band, channel_width) in raw_phy_info.items():
            if band is not None or parse_channel_width_mhz(channel_width) is not None:
                bssid_phy_weights[bssid] = compute_link_weight(band, channel_width)
            else:
                bssid_phy_weights[bssid] = BAND_WEIGHT_UNKNOWN if any_phy_info else 1.0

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

            overlap = {
                b: float(p.get("perturbation_score", 0.0))
                for b, p in bssid_profs.items()
                if b in live_perturbations and isinstance(p, Mapping)
            }
            if not overlap:
                standby_reasons[rid] = REASON_NO_OVERLAPPING_BSSIDS
                continue

            room_vectors[rid] = overlap
            room_sample_counts[rid] = sample_count
            room_total_profile_bssids[rid] = len(bssid_profs)

            # Combine band & channel-width weights with 3D Fresnel weights
            f_row = self._fresnel_matrix.get(rid) or {}
            w_map: Dict[str, float] = {}
            f_vals: List[float] = []
            for b in overlap:
                fw = float(f_row.get(b, 0.0))
                phy_w = float(bssid_phy_weights.get(b, 1.0))
                w_map[b] = round(phy_w * (1.0 + self.cfg.fresnel_alpha * fw), 6)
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
                adapters=adapters_summary,
            )

        # 5. Compute perturbation energy, Bayesian posteriors, and cosine similarities
        energy = math.sqrt(
            sum(v * v for v in live_perturbations.values())
            / max(1, len(live_perturbations))
        )
        is_quiet_scene = energy < self.cfg.quiet_energy_threshold

        all_candidate_bssids = sorted(
            {b for vec in room_vectors.values() for b in vec}
        )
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
            # Normalize by matched BSSID count so rooms with different BSSID counts compare fairly
            log_likelihoods[rid] = ll / max(1, len(r_vec))

        # Quiet hypothesis log-likelihood on shared BSSIDs (using matching PHY weights)
        quiet_weights = {b: float(bssid_phy_weights.get(b, 1.0)) for b in all_candidate_bssids}
        quiet_ll = _quiet_log_likelihood(
            live_perturbations,
            all_candidate_bssids,
            quiet_weights,
            sigma=self.cfg.min_perturbation_std,
        ) / max(1, len(all_candidate_bssids))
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

        # Bounded optional multi-radio & stationary orientation confidence modifiers
        lte_boost = self._bounded_adapter_boost(lte_adapter, max_boost=0.15, require_perturbed=True)
        rtl_boost = self._bounded_adapter_boost(rtl_adapter, max_boost=0.12, require_perturbed=True)
        sensor_boost = (
            self._bounded_adapter_boost(sensor_adapter, max_boost=0.08, require_perturbed=False)
            if isinstance(sensor_adapter, Mapping) and sensor_adapter.get("stationary") is True
            else 0.0
        )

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
            # Fresnel 3D volume intersection, posterior separation margin, and bounded
            # optional multi-radio/orientation modifiers.
            vol_conf = (
                0.40 * coverage
                + 0.25 * maturity
                + 0.20 * fresnel_factor
                + 0.15 * min(1.0, margin + (0.5 if is_quiet_scene else 0.0))
            )

            if not is_quiet_scene and prob >= self.cfg.occupied_prob_threshold:
                state = STATE_OCCUPIED
                vol_conf += lte_boost + rtl_boost + sensor_boost
                if prob > best_occupied_prob:
                    best_occupied_prob = prob
                    active_room = rid
            else:
                state = STATE_QUIET
                vol_conf += sensor_boost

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
            sample_ts=float(sample_ts),
            now=ts_now,
            rooms_out=rooms_out,
            active_room=active_room,
            perturbation_energy=round(energy, 4),
            adapters=adapters_summary,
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
        adapters: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        return {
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
            "adapters": dict(adapters) if adapters is not None else self._adapter_summary(None, None, None),
            "rooms": rooms_out,
        }
