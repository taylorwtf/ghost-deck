"""Reference time source ingestion, RTC holdover drift monitor, and fusion engine.

Source priority (strictly ZERO-MOCK):
1. Primary: Checksum-verified GNSS UTC timestamps from:
   - Direct NMEA ``$xxRMC`` frames via ``deck.lab.gnss_probe.nmea_capture.parse_rmc()``
   - Direct UBX ``NAV-PVT`` frames via ``deck.lab.gnss_probe.nmea_capture.parse_ubx_nav_pvt()``
   - ``deck/lab/gnss_probe/out/status.json`` and ``out/gnss_lab.jsonl``
2. Secondary: Modem ``qc_offset`` from ``/data/adb/edge-core/decode_state.json``
   (``deck/lte_decode.py:L386-L393``) when GNSS is absent or unlocked.
3. Holdover telemetry: ``/dev/rtc0`` offset and drift rate monitoring.
4. Fallback: ``STANDBY`` (stratum 16, ``offset_s=None``) when neither GNSS nor
   fresh modem ``qc_offset`` is available.
"""

from __future__ import annotations

import collections
import fcntl
import json
import math
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Deque, Dict, Mapping, Optional, Tuple, Union

from deck.lab.gnss_probe import (
    STANDBY_STATES as GNSS_STANDBY_STATES,
    STATE_LIVE_USB_NMEA,
    STATE_LIVE_USB_UBX,
    STATE_STANDBY_NO_USB_DRIVER,
)
from deck.lab.gnss_probe.nmea_capture import (
    demux_gnss_stream,
    parse_rmc,
    parse_ubx_nav_pvt,
)

from . import (
    DEFAULT_DECODE_STATE_PATH,
    DEFAULT_GNSS_JSONL_PATH,
    DEFAULT_GNSS_STATUS_PATH,
    DEFAULT_MAX_DECODE_STATE_AGE_S,
    DEFAULT_MAX_GNSS_AGE_S,
    DEFAULT_RTC_PATH,
    LEGACY_GNSS_OUT_DIR,
    MODEM_QC_STRATUM,
    STATE_LIVE_GNSS,
    STATE_LIVE_MODEM_QC,
    STATE_STANDBY,
    resolve_gnss_artifact_dir,
)
from .capabilities import read_rtc_time
from .io_utils import (
    DEFAULT_MAX_JSON_READ_BYTES,
    parse_utc_iso,
    read_regular_file_bytes,
    read_regular_file_tail_bytes,
    utc_iso,
)

LIVE_GNSS_STATES = frozenset({STATE_LIVE_USB_NMEA, STATE_LIVE_USB_UBX})
MAX_FUTURE_SKEW_S = 5.0
MAX_GNSS_STREAM_BUF_BYTES = 4096


@dataclass
class TimeSample:
    """Normalized reference clock measurement against local ``CLOCK_REALTIME``."""

    source: str
    state: str
    stratum: int
    ref_id: str
    ref_epoch: float
    local_ts: float
    offset_s: float
    utc_time: str
    age_s: float = 0.0
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": self.source,
            "state": self.state,
            "stratum": self.stratum,
            "ref_id": self.ref_id,
            "ref_epoch": round(self.ref_epoch, 6),
            "local_ts": round(self.local_ts, 6),
            "offset_s": round(self.offset_s, 6),
            "utc_time": self.utc_time,
            "age_s": round(self.age_s, 3),
            "metadata": dict(self.metadata),
        }


def _is_finite_number(val: Any) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    return math.isfinite(float(val))


def monotonic_raw_now() -> float:
    """Return an unadjusted monotonic timestamp in seconds."""
    clock_raw = getattr(time, "CLOCK_MONOTONIC_RAW", None)
    if clock_raw is not None and hasattr(time, "clock_gettime"):
        try:
            return float(time.clock_gettime(clock_raw))
        except OSError:
            pass
    return float(time.monotonic())


_monotonic_now = monotonic_raw_now


def ingest_nmea_rmc(
    sentence: str,
    local_ts: Optional[float] = None,
) -> Optional[TimeSample]:
    """Parse a checksum-verified NMEA ``$xxRMC`` sentence into a ``TimeSample``."""
    parsed = parse_rmc(sentence)
    if parsed is None:
        return None
    if not parsed.get("fix_valid") or parsed.get("status") != "A":
        return None
    ref_epoch = parse_utc_iso(parsed.get("utc_time"))
    if ref_epoch is None:
        return None
    now = time.time() if local_ts is None else float(local_ts)
    return TimeSample(
        source="gnss_nmea",
        state=STATE_LIVE_GNSS,
        stratum=1,
        ref_id="GNSS",
        ref_epoch=ref_epoch,
        local_ts=now,
        offset_s=ref_epoch - now,
        utc_time=parsed["utc_time"],
        age_s=0.0,
        metadata={
            "talker": parsed.get("talker"),
            "sentence": "RMC",
        },
    )


def ingest_ubx_nav_pvt(
    frame: bytes,
    local_ts: Optional[float] = None,
) -> Optional[TimeSample]:
    """Parse a checksum-verified UBX ``NAV-PVT`` frame into a ``TimeSample``."""
    parsed = parse_ubx_nav_pvt(frame)
    if parsed is None:
        return None
    if not parsed.get("fix_valid"):
        return None
    ref_epoch = parse_utc_iso(parsed.get("utc_time"))
    if ref_epoch is None:
        return None
    now = time.time() if local_ts is None else float(local_ts)
    return TimeSample(
        source="gnss_ubx",
        state=STATE_LIVE_GNSS,
        stratum=1,
        ref_id="GNSS",
        ref_epoch=ref_epoch,
        local_ts=now,
        offset_s=ref_epoch - now,
        utc_time=parsed["utc_time"],
        age_s=0.0,
        metadata={
            "protocol": "UBX_NAV_PVT",
            "fix_type": parsed.get("fix_type"),
            "sats": parsed.get("sats"),
        },
    )


def ingest_gnss_stream_bytes(
    buf: bytearray,
    local_ts: Optional[float] = None,
) -> Optional[TimeSample]:
    """Extract the newest valid UTC ``TimeSample`` from a mixed NMEA/UBX byte buffer."""
    now = time.time() if local_ts is None else float(local_ts)
    latest: Optional[TimeSample] = None

    for kind, payload in demux_gnss_stream(buf):
        if kind == "ubx_nav_pvt":
            if payload.get("fix_valid"):
                ref_epoch = parse_utc_iso(payload.get("utc_time"))
                if ref_epoch is not None:
                    latest = TimeSample(
                        source="gnss_ubx",
                        state=STATE_LIVE_GNSS,
                        stratum=1,
                        ref_id="GNSS",
                        ref_epoch=ref_epoch,
                        local_ts=now,
                        offset_s=ref_epoch - now,
                        utc_time=payload["utc_time"],
                        age_s=0.0,
                        metadata={
                            "protocol": "UBX_NAV_PVT",
                            "fix_type": payload.get("fix_type"),
                            "sats": payload.get("sats"),
                        },
                    )
        elif kind == "nmea_line":
            sample = ingest_nmea_rmc(payload, local_ts=now)
            if sample is not None:
                latest = sample

    # Cap buffer growth on malformed or unterminated streams
    if len(buf) > MAX_GNSS_STREAM_BUF_BYTES:
        del buf[: len(buf) - MAX_GNSS_STREAM_BUF_BYTES]

    return latest


def _sample_from_gnss_record(
    record: Dict[str, Any],
    source_name: str,
    now_ts: float,
    max_age_s: float,
) -> Optional[TimeSample]:
    if not isinstance(record, dict):
        return None
    state = record.get("state")
    if state not in LIVE_GNSS_STATES:
        return None
    if "fix_valid" in record and not bool(record.get("fix_valid")):
        return None
    sample_ts = record.get("ts")
    if not _is_finite_number(sample_ts):
        return None
    sample_ts_f = float(sample_ts)
    age_s = now_ts - sample_ts_f
    if age_s > max_age_s or age_s < -MAX_FUTURE_SKEW_S:
        return None
    utc_str = record.get("utc_time")
    ref_epoch = parse_utc_iso(utc_str)
    if ref_epoch is None:
        return None

    return TimeSample(
        source=source_name,
        state=STATE_LIVE_GNSS,
        stratum=1,
        ref_id="GNSS",
        ref_epoch=ref_epoch,
        local_ts=sample_ts_f,
        offset_s=ref_epoch - sample_ts_f,
        utc_time=utc_str,
        age_s=max(0.0, age_s),
        metadata={
            "gnss_state": state,
            "sats": record.get("sats"),
            "device": record.get("device"),
        },
    )


def _fresh_non_live_gnss_ts(
    record: Any,
    now_ts: float,
    max_age_s: float,
) -> Optional[float]:
    """Return record timestamp if ``record`` is a fresh non-live GNSS status."""
    if not isinstance(record, dict):
        return None
    sample_ts = record.get("ts")
    if not _is_finite_number(sample_ts):
        return None
    sample_ts_f = float(sample_ts)
    age_s = now_ts - sample_ts_f
    if age_s > max_age_s or age_s < -MAX_FUTURE_SKEW_S:
        return None
    state = record.get("state")
    is_live_state = state in LIVE_GNSS_STATES
    fix_invalid = "fix_valid" in record and not bool(record.get("fix_valid"))
    if (not is_live_state) or fix_invalid:
        return sample_ts_f
    return None


def _read_gnss_status_record_with_state(
    status_path: Optional[Union[str, Path]] = None,
    now_ts: Optional[float] = None,
    max_age_s: float = DEFAULT_MAX_GNSS_AGE_S,
    max_bytes: int = DEFAULT_MAX_JSON_READ_BYTES,
    env: Optional[Mapping[str, str]] = None,
    legacy_gnss_dir: Optional[Union[str, Path]] = LEGACY_GNSS_OUT_DIR,
) -> Tuple[Optional[TimeSample], Optional[float], Optional[str]]:
    """Read GNSS ``status.json`` returning ``(live_sample, fresh_non_live_ts, gnss_state)``."""
    effective_path = (
        Path(status_path)
        if status_path is not None
        else (
            resolve_gnss_artifact_dir(env=env, legacy_dir=legacy_gnss_dir).path
            / DEFAULT_GNSS_STATUS_PATH.name
        )
    )
    loaded = read_regular_file_bytes(effective_path, max_bytes=max_bytes)
    if loaded is None:
        return None, None, None
    raw, _st = loaded
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        return None, None, None
    now = time.time() if now_ts is None else float(now_ts)
    raw_state = data.get("state") if isinstance(data, dict) else None
    gnss_state = str(raw_state) if isinstance(raw_state, str) and raw_state else None
    sample = _sample_from_gnss_record(data, "gnss_status", now, max_age_s)
    if sample is not None:
        return sample, None, gnss_state
    non_live_ts = _fresh_non_live_gnss_ts(data, now, max_age_s)
    observed_state = (
        gnss_state
        if (non_live_ts is not None or gnss_state in GNSS_STANDBY_STATES)
        else None
    )
    return None, non_live_ts, observed_state


def _read_gnss_status_record(
    status_path: Optional[Union[str, Path]] = None,
    now_ts: Optional[float] = None,
    max_age_s: float = DEFAULT_MAX_GNSS_AGE_S,
    max_bytes: int = DEFAULT_MAX_JSON_READ_BYTES,
) -> Tuple[Optional[TimeSample], Optional[float]]:
    """Read GNSS ``status.json`` returning ``(live_sample, fresh_non_live_ts)``."""
    sample, non_live_ts, _state = _read_gnss_status_record_with_state(
        status_path=status_path,
        now_ts=now_ts,
        max_age_s=max_age_s,
        max_bytes=max_bytes,
    )
    return sample, non_live_ts


def read_gnss_status_file(
    status_path: Optional[Union[str, Path]] = None,
    now_ts: Optional[float] = None,
    max_age_s: float = DEFAULT_MAX_GNSS_AGE_S,
    max_bytes: int = DEFAULT_MAX_JSON_READ_BYTES,
) -> Optional[TimeSample]:
    """Read a live GNSS UTC reference from ``gnss_probe`` ``status.json``."""
    sample, _non_live_ts = _read_gnss_status_record(
        status_path=status_path,
        now_ts=now_ts,
        max_age_s=max_age_s,
        max_bytes=max_bytes,
    )
    return sample


def read_gnss_jsonl_tail(
    jsonl_path: Optional[Union[str, Path]] = None,
    now_ts: Optional[float] = None,
    max_age_s: float = DEFAULT_MAX_GNSS_AGE_S,
    tail_bytes: int = 16384,
) -> Optional[TimeSample]:
    """Read the newest valid GNSS UTC reference from ``gnss_probe`` ``gnss_lab.jsonl``."""
    effective_path = (
        Path(jsonl_path)
        if jsonl_path is not None
        else (resolve_gnss_artifact_dir().path / DEFAULT_GNSS_JSONL_PATH.name)
    )
    raw = read_regular_file_tail_bytes(
        effective_path,
        tail_bytes=tail_bytes,
        max_tail_bytes=DEFAULT_MAX_JSON_READ_BYTES,
    )
    if not raw:
        return None

    now = time.time() if now_ts is None else float(now_ts)
    lines = raw.decode("utf-8", errors="replace").splitlines()
    for line in reversed(lines):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            rec = json.loads(stripped)
        except ValueError:
            continue
        sample = _sample_from_gnss_record(rec, "gnss_jsonl", now, max_age_s)
        if sample is not None:
            return sample
        if _fresh_non_live_gnss_ts(rec, now, max_age_s) is not None:
            return None
    return None


def read_modem_qc_offset(
    decode_state_path: Union[str, Path] = DEFAULT_DECODE_STATE_PATH,
    now_ts: Optional[float] = None,
    max_age_s: float = DEFAULT_MAX_DECODE_STATE_AGE_S,
    max_bytes: int = DEFAULT_MAX_JSON_READ_BYTES,
) -> Optional[TimeSample]:
    """Read secondary offline ``qc_offset`` from ``/data/adb/edge-core/decode_state.json``.

    In ``deck/lte_decode.py`` (``qc_ts()`` and ``_decode_once_locked()``),
    ``st["qc_offset"]`` is computed as ``modem_qc_utc_ts - ring_file_mtime``
    (seconds, rounded to 0.1s), matching the ``ref_time - local_time`` sign
    convention, and tagged with ``qc_timescale: "utc"``. Untagged legacy or
    non-UTC offsets are rejected so pre-fix GPS-time values are never promoted.
    """
    path = Path(decode_state_path)
    loaded = read_regular_file_bytes(path, max_bytes=max_bytes)
    if loaded is None:
        return None
    raw, st = loaded
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None

    now = time.time() if now_ts is None else float(now_ts)
    raw_ts = data.get("qc_offset_ts")
    if "qc_offset_ts" in data and raw_ts is not None:
        if not _is_finite_number(raw_ts):
            return None
        ref_mtime = float(raw_ts)
        ts_source = "qc_offset_ts"
    else:
        ref_mtime = float(st.st_mtime)
        ts_source = "file_mtime"

    age_s = now - ref_mtime
    if age_s > max_age_s or age_s < -MAX_FUTURE_SKEW_S:
        return None

    if data.get("qc_timescale") != "utc":
        return None

    raw_offset = data.get("qc_offset")
    if not _is_finite_number(raw_offset):
        return None
    offset_s = float(raw_offset)
    ref_epoch = now + offset_s

    meta: Dict[str, Any] = {
        "decode_state_path": str(path),
        "mtime": round(st.st_mtime, 3),
        "freshness_source": ts_source,
        "qc_timescale": "utc",
    }
    if ts_source == "qc_offset_ts":
        meta["qc_offset_ts"] = round(ref_mtime, 3)
    qc_src = data.get("qc_offset_source")
    if isinstance(qc_src, str) and qc_src:
        meta["qc_offset_source"] = qc_src
    raw_leap = data.get("qc_leap_seconds")
    if _is_finite_number(raw_leap):
        meta["qc_leap_seconds"] = int(raw_leap) if float(raw_leap).is_integer() else float(raw_leap)

    return TimeSample(
        source="modem_qc",
        state=STATE_LIVE_MODEM_QC,
        stratum=MODEM_QC_STRATUM,
        ref_id="LTE",
        ref_epoch=ref_epoch,
        local_ts=now,
        offset_s=offset_s,
        utc_time=utc_iso(ref_epoch),
        age_s=max(0.0, age_s),
        metadata=meta,
    )


class RtcDriftMonitor:
    """Monitors ``/dev/rtc0`` offset against ``CLOCK_REALTIME`` and estimates drift (ppm)."""

    def __init__(
        self,
        rtc_path: Union[str, Path] = DEFAULT_RTC_PATH,
        ioctl_fn: Callable[..., Any] = fcntl.ioctl,
        min_window_s: float = 300.0,
        max_window_s: float = 3600.0,
        step_threshold_s: float = 2.0,
    ) -> None:
        self.rtc_path = Path(rtc_path)
        self.ioctl_fn = ioctl_fn
        self.min_window_s = float(min_window_s)
        self.max_window_s = max(float(max_window_s), self.min_window_s)
        self.step_threshold_s = float(step_threshold_s)
        max_samples = max(4096, int(self.max_window_s * 2) + 1)
        self._samples: Deque[Tuple[float, float]] = collections.deque(maxlen=max_samples)
        self._last_local_ts: Optional[float] = None
        self._last_offset_s: Optional[float] = None
        self._last_drift_ppm: Optional[float] = None

    def _compute_drift_ppm(self) -> Optional[float]:
        """Estimate RTC drift (ppm) via OLS regression of (rtc_epoch - mono_ts) vs mono_ts."""
        n = len(self._samples)
        if n < 2:
            return None
        x0, rtc0 = self._samples[0]
        span_s = self._samples[-1][0] - x0
        if span_s < self.min_window_s:
            return None

        # Shift by first sample to preserve floating-point precision on large epochs.
        xs = [m - x0 for m, _ in self._samples]
        ys = [(r - rtc0) - (m - x0) for m, r in self._samples]
        mean_x = sum(xs) / n
        mean_y = sum(ys) / n

        s_xx = 0.0
        s_xy = 0.0
        for dx, dy in zip(xs, ys):
            cx = dx - mean_x
            s_xx += cx * cx
            s_xy += cx * (dy - mean_y)

        if s_xx <= 0.0:
            return None
        drift_ppm = round((s_xy / s_xx) * 1e6, 3)
        return 0.0 if drift_ppm == 0.0 else drift_ppm

    def sample(
        self,
        local_ts: Optional[float] = None,
        mono_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Take one non-destructive RTC reading and compute offset & drift telemetry."""
        now = time.time() if local_ts is None else float(local_ts)
        res = read_rtc_time(self.rtc_path, ioctl_fn=self.ioctl_fn)
        if not res["ok"] or res["rtc_epoch"] is None:
            return {
                "path": str(self.rtc_path),
                "available": False,
                "errno": res["errno"],
                "errno_name": res["errno_name"],
                "rtc_utc": None,
                "rtc_offset_s": None,
                "rtc_drift_ppm": self._last_drift_ppm,
            }

        mono = _monotonic_now() if mono_ts is None else float(mono_ts)
        rtc_epoch = float(res["rtc_epoch"])
        offset_s = rtc_epoch - now

        if self._samples:
            prev_mono, prev_rtc = self._samples[-1]
            d_mono = mono - prev_mono
            if d_mono <= 0.0 or abs((rtc_epoch - prev_rtc) - d_mono) > self.step_threshold_s:
                self._samples.clear()
                self._last_drift_ppm = None

        self._samples.append((mono, rtc_epoch))
        while len(self._samples) > 1 and (mono - self._samples[0][0]) > self.max_window_s:
            self._samples.popleft()

        drift_ppm = self._compute_drift_ppm()
        self._last_drift_ppm = drift_ppm
        self._last_local_ts = now
        self._last_offset_s = offset_s

        return {
            "path": str(self.rtc_path),
            "available": True,
            "errno": 0,
            "errno_name": None,
            "rtc_utc": res["rtc_utc"],
            "rtc_offset_s": round(offset_s, 6),
            "rtc_drift_ppm": drift_ppm,
        }


class ChronometerFusion:
    """Fuses GNSS UTC, modem ``qc_offset``, and ``/dev/rtc0`` holdover telemetry."""

    def __init__(
        self,
        gnss_status_path: Optional[Union[str, Path]] = None,
        gnss_jsonl_path: Optional[Union[str, Path]] = None,
        decode_state_path: Union[str, Path] = DEFAULT_DECODE_STATE_PATH,
        rtc_path: Union[str, Path] = DEFAULT_RTC_PATH,
        max_gnss_age_s: float = DEFAULT_MAX_GNSS_AGE_S,
        max_decode_state_age_s: float = DEFAULT_MAX_DECODE_STATE_AGE_S,
        ioctl_fn: Callable[..., Any] = fcntl.ioctl,
        env: Optional[Mapping[str, str]] = None,
        legacy_gnss_dir: Optional[Union[str, Path]] = LEGACY_GNSS_OUT_DIR,
    ) -> None:
        self._explicit_gnss_status_path = (
            Path(gnss_status_path) if gnss_status_path is not None else None
        )
        self._explicit_gnss_jsonl_path = (
            Path(gnss_jsonl_path) if gnss_jsonl_path is not None else None
        )
        self._env = env
        self._legacy_gnss_dir = Path(legacy_gnss_dir) if legacy_gnss_dir is not None else None
        self.decode_state_path = Path(decode_state_path)
        self.max_gnss_age_s = float(max_gnss_age_s)
        self.max_decode_state_age_s = float(max_decode_state_age_s)
        self.rtc_monitor = RtcDriftMonitor(rtc_path=rtc_path, ioctl_fn=ioctl_fn)
        self._live_gnss_sample: Optional[TimeSample] = None
        self.gnss_status_path: Path = DEFAULT_GNSS_STATUS_PATH
        self.gnss_jsonl_path: Path = DEFAULT_GNSS_JSONL_PATH
        self.gnss_artifact_source: str = "runtime"
        self._resolve_gnss_artifacts()

    def _resolve_gnss_artifacts(self) -> Dict[str, Any]:
        """Resolve upstream GNSS status/JSONL paths, preferring runtime dir over legacy out/."""
        if (
            self._explicit_gnss_status_path is not None
            and self._explicit_gnss_jsonl_path is not None
        ):
            status_path = self._explicit_gnss_status_path
            jsonl_path = self._explicit_gnss_jsonl_path
            source_tier = "explicit"
            deprecation_warning = None
        else:
            resolved = resolve_gnss_artifact_dir(
                env=self._env,
                legacy_dir=self._legacy_gnss_dir,
            )
            status_path = (
                self._explicit_gnss_status_path
                if self._explicit_gnss_status_path is not None
                else (resolved.path / DEFAULT_GNSS_STATUS_PATH.name)
            )
            jsonl_path = (
                self._explicit_gnss_jsonl_path
                if self._explicit_gnss_jsonl_path is not None
                else (resolved.path / DEFAULT_GNSS_JSONL_PATH.name)
            )
            source_tier = resolved.source_tier
            deprecation_warning = resolved.deprecation_warning

        self.gnss_status_path = status_path
        self.gnss_jsonl_path = jsonl_path
        self.gnss_artifact_source = source_tier
        return {
            "status_path": str(status_path),
            "jsonl_path": str(jsonl_path),
            "source_tier": source_tier,
            "deprecation_warning": deprecation_warning,
        }

    def feed_nmea_sentence(
        self, sentence: str, local_ts: Optional[float] = None
    ) -> Optional[TimeSample]:
        """Ingest a live NMEA RMC sentence as primary GNSS reference."""
        sample = ingest_nmea_rmc(sentence, local_ts=local_ts)
        if sample is not None:
            self._live_gnss_sample = sample
        return sample

    def feed_ubx_frame(
        self, frame: bytes, local_ts: Optional[float] = None
    ) -> Optional[TimeSample]:
        """Ingest a live UBX NAV-PVT frame as primary GNSS reference."""
        sample = ingest_ubx_nav_pvt(frame, local_ts=local_ts)
        if sample is not None:
            self._live_gnss_sample = sample
        return sample

    def _select_gnss_sample_with_state(
        self, now_ts: float
    ) -> Tuple[Optional[TimeSample], Optional[str]]:
        candidates = []

        if self._live_gnss_sample is not None:
            age = now_ts - self._live_gnss_sample.local_ts
            if -MAX_FUTURE_SKEW_S <= age <= self.max_gnss_age_s:
                s = self._live_gnss_sample
                candidates.append(
                    TimeSample(
                        source=s.source,
                        state=s.state,
                        stratum=s.stratum,
                        ref_id=s.ref_id,
                        ref_epoch=s.ref_epoch,
                        local_ts=s.local_ts,
                        offset_s=s.offset_s,
                        utc_time=s.utc_time,
                        age_s=max(0.0, age),
                        metadata=dict(s.metadata),
                    )
                )

        status_sample, status_non_live_ts, gnss_state = _read_gnss_status_record_with_state(
            self.gnss_status_path,
            now_ts=now_ts,
            max_age_s=self.max_gnss_age_s,
        )
        if status_sample is not None:
            candidates.append(status_sample)

        jsonl_sample = read_gnss_jsonl_tail(
            self.gnss_jsonl_path, now_ts=now_ts, max_age_s=self.max_gnss_age_s
        )
        if jsonl_sample is not None and (
            status_non_live_ts is None or jsonl_sample.local_ts > status_non_live_ts
        ):
            candidates.append(jsonl_sample)

        if not candidates:
            return None, gnss_state
        # Pick the freshest GNSS reference sample
        candidates.sort(key=lambda item: item.local_ts, reverse=True)
        chosen = candidates[0]
        chosen_state = (chosen.metadata or {}).get("gnss_state") or gnss_state
        return chosen, chosen_state

    def _select_gnss_sample(self, now_ts: float) -> Optional[TimeSample]:
        sample, _state = self._select_gnss_sample_with_state(now_ts)
        return sample

    def poll(
        self,
        now_ts: Optional[float] = None,
        mono_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Poll all configured time sources and return fused state + RTC holdover."""
        now = time.time() if now_ts is None else float(now_ts)
        rtc_info = self.rtc_monitor.sample(local_ts=now, mono_ts=mono_ts)
        gnss_artifacts = self._resolve_gnss_artifacts()

        # 1. Primary: GNSS UTC
        gnss_sample, gnss_state = self._select_gnss_sample_with_state(now)
        gnss_artifacts["gnss_state"] = gnss_state
        if gnss_sample is not None:
            return {
                "ts": round(now, 3),
                "utc_time": utc_iso(now),
                "state": STATE_LIVE_GNSS,
                "reason": f"primary GNSS UTC active ({gnss_sample.source})",
                "active_source": gnss_sample.source,
                "stratum": 1,
                "ref_id": gnss_sample.ref_id,
                "offset_s": round(gnss_sample.offset_s, 6),
                "sample": gnss_sample,
                "rtc": rtc_info,
                "gnss_artifacts": gnss_artifacts,
            }

        # 2. Secondary: Modem qc_offset
        modem_sample = read_modem_qc_offset(
            self.decode_state_path,
            now_ts=now,
            max_age_s=self.max_decode_state_age_s,
        )
        if modem_sample is not None:
            reason = (
                f"GNSS standby ({STATE_STANDBY_NO_USB_DRIVER}); using secondary modem qc_offset"
                if gnss_state == STATE_STANDBY_NO_USB_DRIVER
                else "GNSS absent/unlocked; using secondary modem qc_offset"
            )
            return {
                "ts": round(now, 3),
                "utc_time": utc_iso(now),
                "state": STATE_LIVE_MODEM_QC,
                "reason": reason,
                "active_source": modem_sample.source,
                "stratum": modem_sample.stratum,
                "ref_id": modem_sample.ref_id,
                "offset_s": round(modem_sample.offset_s, 6),
                "sample": modem_sample,
                "rtc": rtc_info,
                "gnss_artifacts": gnss_artifacts,
            }

        # 3. ZERO-MOCK fallback: STANDBY
        standby_reason = (
            f"GNSS standby ({STATE_STANDBY_NO_USB_DRIVER}); "
            "no fresh modem qc_offset source available"
            if gnss_state == STATE_STANDBY_NO_USB_DRIVER
            else "no fresh GNSS UTC or modem qc_offset source available"
        )
        return {
            "ts": round(now, 3),
            "utc_time": utc_iso(now),
            "state": STATE_STANDBY,
            "reason": standby_reason,
            "active_source": None,
            "stratum": 16,
            "ref_id": "INIT",
            "offset_s": None,
            "sample": None,
            "rtc": rtc_info,
            "gnss_artifacts": gnss_artifacts,
        }
