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

import fcntl
import json
import math
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Tuple, Union

try:
    from deck.lab.runtime import lab_runtime_dir
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = Path(__file__).resolve().parent.parent
    if str(_lab_dir) not in sys.path:
        sys.path.append(str(_lab_dir))
    from runtime import lab_runtime_dir  # type: ignore

from deck.lab.gnss_probe import STATE_LIVE_USB_NMEA, STATE_LIVE_USB_UBX
from deck.lab.gnss_probe.nmea_capture import (
    extract_ubx_nav_pvt_frames,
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
    STATE_LIVE_GNSS,
    STATE_LIVE_MODEM_QC,
    STATE_STANDBY,
)
from .capabilities import read_rtc_time
from .io_utils import parse_utc_iso, utc_iso

LIVE_GNSS_STATES = frozenset({STATE_LIVE_USB_NMEA, STATE_LIVE_USB_UBX})
MAX_FUTURE_SKEW_S = 5.0
CLOCK_STEP_THRESHOLD_S = 2.0
RTC_IMPLAUSIBLE_STEP_MIN_S = 5.0
RTC_IMPLAUSIBLE_BACKWARD_S = -2.0
RTC_IMPLAUSIBLE_RATE_FRACTION = 0.05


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
    monotonic_ts: Optional[float] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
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
        if self.monotonic_ts is not None:
            payload["monotonic_ts"] = round(self.monotonic_ts, 6)
        return payload


@dataclass
class _FileObservation:
    """Monotonic observation anchor for a file-backed reference time source."""

    signature: Tuple[Any, ...]
    sample_mono_ts: float
    ref_epoch: float
    sample: TimeSample


def _resolve_gnss_path(
    path: Optional[Union[str, Path]],
    filename: str,
    env: Optional[Mapping[str, str]] = None,
) -> Path:
    if path is not None:
        return Path(path)
    return lab_runtime_dir("gnss_probe", env=env) / filename


def _is_finite_number(val: Any) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    return math.isfinite(float(val))


def ingest_nmea_rmc(
    sentence: str,
    local_ts: Optional[float] = None,
    monotonic_ts: Optional[float] = None,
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
    mono = (
        float(monotonic_ts)
        if monotonic_ts is not None
        else (time.monotonic() if local_ts is None else None)
    )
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
        monotonic_ts=mono,
        metadata={
            "talker": parsed.get("talker"),
            "sentence": "RMC",
        },
    )


def ingest_ubx_nav_pvt(
    frame: bytes,
    local_ts: Optional[float] = None,
    monotonic_ts: Optional[float] = None,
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
    mono = (
        float(monotonic_ts)
        if monotonic_ts is not None
        else (time.monotonic() if local_ts is None else None)
    )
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
        monotonic_ts=mono,
        metadata={
            "protocol": "UBX_NAV_PVT",
            "fix_type": parsed.get("fix_type"),
            "sats": parsed.get("sats"),
        },
    )


def ingest_gnss_stream_bytes(
    buf: bytearray,
    local_ts: Optional[float] = None,
    monotonic_ts: Optional[float] = None,
) -> Optional[TimeSample]:
    """Extract the newest valid UTC ``TimeSample`` from a mixed NMEA/UBX byte buffer."""
    now = time.time() if local_ts is None else float(local_ts)
    mono = (
        float(monotonic_ts)
        if monotonic_ts is not None
        else (time.monotonic() if local_ts is None else None)
    )
    latest: Optional[TimeSample] = None

    # 1. Extract UBX NAV-PVT frames first (modifies buf in-place)
    for pvt in extract_ubx_nav_pvt_frames(buf):
        if pvt.get("fix_valid"):
            ref_epoch = parse_utc_iso(pvt.get("utc_time"))
            if ref_epoch is not None:
                latest = TimeSample(
                    source="gnss_ubx",
                    state=STATE_LIVE_GNSS,
                    stratum=1,
                    ref_id="GNSS",
                    ref_epoch=ref_epoch,
                    local_ts=now,
                    offset_s=ref_epoch - now,
                    utc_time=pvt["utc_time"],
                    age_s=0.0,
                    monotonic_ts=mono,
                    metadata={
                        "protocol": "UBX_NAV_PVT",
                        "fix_type": pvt.get("fix_type"),
                        "sats": pvt.get("sats"),
                    },
                )

    # 2. Consume complete NMEA lines
    while b"\n" in buf:
        nl = buf.index(b"\n")
        raw_line = bytes(buf[: nl + 1])
        del buf[: nl + 1]
        line = raw_line.decode("ascii", errors="ignore").strip()
        if not line.startswith("$"):
            continue
        sample = ingest_nmea_rmc(line, local_ts=now, monotonic_ts=mono)
        if sample is not None:
            latest = sample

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


def read_gnss_status_file(
    status_path: Optional[Union[str, Path]] = None,
    now_ts: Optional[float] = None,
    max_age_s: float = DEFAULT_MAX_GNSS_AGE_S,
) -> Optional[TimeSample]:
    """Read a live GNSS UTC reference from ``gnss_probe/status.json``."""
    path = _resolve_gnss_path(status_path, DEFAULT_GNSS_STATUS_PATH.name)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    now = time.time() if now_ts is None else float(now_ts)
    return _sample_from_gnss_record(data, "gnss_status", now, max_age_s)


def read_gnss_jsonl_tail(
    jsonl_path: Optional[Union[str, Path]] = None,
    now_ts: Optional[float] = None,
    max_age_s: float = DEFAULT_MAX_GNSS_AGE_S,
    tail_bytes: int = 16384,
) -> Optional[TimeSample]:
    """Read the newest valid GNSS UTC reference from ``gnss_probe/gnss_lab.jsonl``."""
    path = _resolve_gnss_path(jsonl_path, DEFAULT_GNSS_JSONL_PATH.name)
    if not path.is_file():
        return None
    try:
        size = path.stat().st_size
        if size <= 0:
            return None
        with open(path, "rb") as fh:
            if size > tail_bytes:
                fh.seek(size - tail_bytes)
            raw = fh.read()
    except OSError:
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
    return None


def read_modem_qc_offset(
    decode_state_path: Union[str, Path] = DEFAULT_DECODE_STATE_PATH,
    now_ts: Optional[float] = None,
    max_age_s: float = DEFAULT_MAX_DECODE_STATE_AGE_S,
) -> Optional[TimeSample]:
    """Read secondary offline ``qc_offset`` from ``/data/adb/edge-core/decode_state.json``.

    In ``deck/lte_decode.py:L389-L391``, ``st["qc_offset"]`` is computed as
    ``modem_qc_ts - ring_file_mtime`` (seconds, rounded to 0.1s), matching the
    ``ref_time - local_time`` sign convention.
    """
    path = Path(decode_state_path)
    if not path.is_file():
        return None
    try:
        st = path.stat()
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None

    now = time.time() if now_ts is None else float(now_ts)
    age_s = now - st.st_mtime
    if age_s > max_age_s or age_s < -MAX_FUTURE_SKEW_S:
        return None

    raw_offset = data.get("qc_offset")
    if not _is_finite_number(raw_offset):
        return None
    offset_s = float(raw_offset)
    ref_epoch = now + offset_s

    return TimeSample(
        source="modem_qc",
        state=STATE_LIVE_MODEM_QC,
        stratum=2,
        ref_id="LTE",
        ref_epoch=ref_epoch,
        local_ts=now,
        offset_s=offset_s,
        utc_time=utc_iso(ref_epoch),
        age_s=max(0.0, age_s),
        metadata={
            "decode_state_path": str(path),
            "mtime": round(st.st_mtime, 3),
        },
    )


class RtcDriftMonitor:
    """Monitors ``/dev/rtc0`` offset against ``CLOCK_REALTIME`` and estimates drift (ppm)."""

    def __init__(
        self,
        rtc_path: Union[str, Path] = DEFAULT_RTC_PATH,
        ioctl_fn: Callable[..., Any] = fcntl.ioctl,
    ) -> None:
        self.rtc_path = Path(rtc_path)
        self.ioctl_fn = ioctl_fn
        self._first_local_ts: Optional[float] = None
        self._first_offset_s: Optional[float] = None
        self._first_mono_ts: Optional[float] = None
        self._first_rtc_epoch: Optional[float] = None
        self._last_local_ts: Optional[float] = None
        self._last_offset_s: Optional[float] = None
        self._last_mono_ts: Optional[float] = None
        self._last_rtc_epoch: Optional[float] = None
        self._last_drift_ppm: Optional[float] = None

    def _anchor(
        self, now: float, mono_now: float, rtc_epoch: float, offset_s: float
    ) -> None:
        self._first_local_ts = now
        self._first_offset_s = offset_s
        self._first_mono_ts = mono_now
        self._first_rtc_epoch = rtc_epoch
        self._last_drift_ppm = None

    def sample(
        self,
        local_ts: Optional[float] = None,
        monotonic_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Take one non-destructive RTC reading and compute offset & drift telemetry."""
        now = time.time() if local_ts is None else float(local_ts)
        if monotonic_ts is not None:
            mono_now = float(monotonic_ts)
        elif local_ts is None:
            mono_now = time.monotonic()
        else:
            # Legacy caller provided explicit local_ts without monotonic_ts.
            mono_now = now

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

        rtc_epoch = float(res["rtc_epoch"])
        offset_s = rtc_epoch - now
        drift_ppm = self._last_drift_ppm

        if self._first_mono_ts is None or self._first_rtc_epoch is None:
            self._anchor(now, mono_now, rtc_epoch, offset_s)
            drift_ppm = None
        else:
            step_dt_mono = (
                mono_now - self._last_mono_ts if self._last_mono_ts is not None else 0.0
            )
            step_dt_rtc = (
                rtc_epoch - self._last_rtc_epoch
                if self._last_rtc_epoch is not None
                else 0.0
            )
            max_step_slack = max(
                RTC_IMPLAUSIBLE_STEP_MIN_S,
                RTC_IMPLAUSIBLE_RATE_FRACTION * max(step_dt_mono, 1.0),
            )
            implausible_rtc_jump = (
                step_dt_mono < 0.0
                or step_dt_rtc < RTC_IMPLAUSIBLE_BACKWARD_S
                or abs(step_dt_rtc - step_dt_mono) > max_step_slack
            )
            if implausible_rtc_jump:
                self._anchor(now, mono_now, rtc_epoch, offset_s)
                drift_ppm = None
            else:
                dt_mono = mono_now - self._first_mono_ts
                if dt_mono >= 1.0:
                    drift_ppm = round(
                        ((rtc_epoch - self._first_rtc_epoch - dt_mono) / dt_mono) * 1e6,
                        3,
                    )
                    self._last_drift_ppm = drift_ppm

        self._last_local_ts = now
        self._last_offset_s = offset_s
        self._last_mono_ts = mono_now
        self._last_rtc_epoch = rtc_epoch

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
    ) -> None:
        self.gnss_status_path = _resolve_gnss_path(
            gnss_status_path, DEFAULT_GNSS_STATUS_PATH.name, env=env
        )
        self.gnss_jsonl_path = _resolve_gnss_path(
            gnss_jsonl_path, DEFAULT_GNSS_JSONL_PATH.name, env=env
        )
        self.decode_state_path = Path(decode_state_path)
        self.max_gnss_age_s = float(max_gnss_age_s)
        self.max_decode_state_age_s = float(max_decode_state_age_s)
        self.rtc_monitor = RtcDriftMonitor(rtc_path=rtc_path, ioctl_fn=ioctl_fn)
        self._live_gnss_sample: Optional[TimeSample] = None
        self._file_obs: Dict[str, _FileObservation] = {}
        self._last_poll_wall_ts: Optional[float] = None
        self._last_poll_mono_ts: Optional[float] = None
        self._last_clock_step_s: float = 0.0
        self._last_clock_step_mono_ts: Optional[float] = None
        self._clock_step_count: int = 0

    def feed_nmea_sentence(
        self,
        sentence: str,
        local_ts: Optional[float] = None,
        monotonic_ts: Optional[float] = None,
    ) -> Optional[TimeSample]:
        """Ingest a live NMEA RMC sentence as primary GNSS reference."""
        sample = ingest_nmea_rmc(
            sentence, local_ts=local_ts, monotonic_ts=monotonic_ts
        )
        if sample is not None:
            self._live_gnss_sample = sample
        return sample

    def feed_ubx_frame(
        self,
        frame: bytes,
        local_ts: Optional[float] = None,
        monotonic_ts: Optional[float] = None,
    ) -> Optional[TimeSample]:
        """Ingest a live UBX NAV-PVT frame as primary GNSS reference."""
        sample = ingest_ubx_nav_pvt(
            frame, local_ts=local_ts, monotonic_ts=monotonic_ts
        )
        if sample is not None:
            self._live_gnss_sample = sample
        return sample

    def _read_gnss_file_tracked(
        self,
        cache_key: str,
        path: Path,
        now_ts: float,
        mono_ts: Optional[float],
        is_jsonl: bool,
    ) -> Optional[TimeSample]:
        if mono_ts is None:
            if is_jsonl:
                return read_gnss_jsonl_tail(
                    path, now_ts=now_ts, max_age_s=self.max_gnss_age_s
                )
            return read_gnss_status_file(
                path, now_ts=now_ts, max_age_s=self.max_gnss_age_s
            )

        if not path.is_file():
            self._file_obs.pop(cache_key, None)
            return None

        try:
            st = path.stat()
        except OSError:
            self._file_obs.pop(cache_key, None)
            return None

        record: Optional[Dict[str, Any]] = None
        if is_jsonl:
            if st.st_size <= 0:
                self._file_obs.pop(cache_key, None)
                return None
            try:
                with open(path, "rb") as fh:
                    if st.st_size > 16384:
                        fh.seek(st.st_size - 16384)
                    raw = fh.read()
            except OSError:
                self._file_obs.pop(cache_key, None)
                return None
            for line in reversed(raw.decode("utf-8", errors="replace").splitlines()):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    candidate = json.loads(stripped)
                except ValueError:
                    continue
                if isinstance(candidate, dict):
                    record = candidate
                    break
        else:
            try:
                parsed = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self._file_obs.pop(cache_key, None)
                return None
            if isinstance(parsed, dict):
                record = parsed

        if record is None:
            self._file_obs.pop(cache_key, None)
            return None

        state = record.get("state")
        if state not in LIVE_GNSS_STATES:
            self._file_obs.pop(cache_key, None)
            return None
        if "fix_valid" in record and not bool(record.get("fix_valid")):
            self._file_obs.pop(cache_key, None)
            return None
        sample_ts = record.get("ts")
        if not _is_finite_number(sample_ts):
            self._file_obs.pop(cache_key, None)
            return None
        sample_ts_f = float(sample_ts)
        utc_str = record.get("utc_time")
        ref_epoch = parse_utc_iso(utc_str)
        if ref_epoch is None:
            self._file_obs.pop(cache_key, None)
            return None

        signature: Tuple[Any, ...] = (
            st.st_mtime_ns,
            st.st_size,
            st.st_ino,
            sample_ts_f,
            utc_str,
            state,
        )
        prev = self._file_obs.get(cache_key)
        if prev is not None and prev.signature == signature:
            mono_age = mono_ts - prev.sample_mono_ts
            if mono_age > self.max_gnss_age_s or mono_age < -MAX_FUTURE_SKEW_S:
                return None
            clamped_age = max(0.0, mono_age)
            adjusted_offset = (prev.ref_epoch + clamped_age) - now_ts
            s = prev.sample
            return TimeSample(
                source=s.source,
                state=s.state,
                stratum=s.stratum,
                ref_id=s.ref_id,
                ref_epoch=s.ref_epoch,
                local_ts=s.local_ts,
                offset_s=adjusted_offset,
                utc_time=s.utc_time,
                age_s=clamped_age,
                monotonic_ts=prev.sample_mono_ts,
                metadata=dict(s.metadata),
            )

        wall_age = now_ts - sample_ts_f
        if wall_age > self.max_gnss_age_s or wall_age < -MAX_FUTURE_SKEW_S:
            self._file_obs.pop(cache_key, None)
            return None

        clamped_age = max(0.0, wall_age)
        sample_mono_ts = mono_ts - clamped_age
        sample = TimeSample(
            source=cache_key,
            state=STATE_LIVE_GNSS,
            stratum=1,
            ref_id="GNSS",
            ref_epoch=ref_epoch,
            local_ts=sample_ts_f,
            offset_s=ref_epoch - sample_ts_f,
            utc_time=utc_str,
            age_s=clamped_age,
            monotonic_ts=sample_mono_ts,
            metadata={
                "gnss_state": state,
                "sats": record.get("sats"),
                "device": record.get("device"),
            },
        )
        self._file_obs[cache_key] = _FileObservation(
            signature=signature,
            sample_mono_ts=sample_mono_ts,
            ref_epoch=ref_epoch,
            sample=sample,
        )
        return sample

    def _read_modem_qc_tracked(
        self,
        now_ts: float,
        mono_ts: Optional[float],
    ) -> Optional[TimeSample]:
        if mono_ts is None:
            return read_modem_qc_offset(
                self.decode_state_path,
                now_ts=now_ts,
                max_age_s=self.max_decode_state_age_s,
            )

        path = self.decode_state_path
        if not path.is_file():
            self._file_obs.pop("modem_qc", None)
            return None
        try:
            st = path.stat()
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._file_obs.pop("modem_qc", None)
            return None
        if not isinstance(data, dict):
            self._file_obs.pop("modem_qc", None)
            return None

        raw_offset = data.get("qc_offset")
        if not _is_finite_number(raw_offset):
            self._file_obs.pop("modem_qc", None)
            return None
        offset_s = float(raw_offset)

        signature: Tuple[Any, ...] = (
            st.st_mtime_ns,
            st.st_size,
            st.st_ino,
            offset_s,
        )
        prev = self._file_obs.get("modem_qc")
        if prev is not None and prev.signature == signature:
            mono_age = mono_ts - prev.sample_mono_ts
            if mono_age > self.max_decode_state_age_s or mono_age < -MAX_FUTURE_SKEW_S:
                return None
            clamped_age = max(0.0, mono_age)
            current_ref = prev.ref_epoch + clamped_age
            adjusted_offset = current_ref - now_ts
            return TimeSample(
                source="modem_qc",
                state=STATE_LIVE_MODEM_QC,
                stratum=2,
                ref_id="LTE",
                ref_epoch=current_ref,
                local_ts=now_ts,
                offset_s=adjusted_offset,
                utc_time=utc_iso(current_ref),
                age_s=clamped_age,
                monotonic_ts=prev.sample_mono_ts,
                metadata=dict(prev.sample.metadata),
            )

        wall_age = now_ts - st.st_mtime
        if wall_age > self.max_decode_state_age_s or wall_age < -MAX_FUTURE_SKEW_S:
            self._file_obs.pop("modem_qc", None)
            return None

        clamped_age = max(0.0, wall_age)
        sample_mono_ts = mono_ts - clamped_age
        ref_epoch_at_sample = st.st_mtime + offset_s
        current_ref = now_ts + offset_s
        sample = TimeSample(
            source="modem_qc",
            state=STATE_LIVE_MODEM_QC,
            stratum=2,
            ref_id="LTE",
            ref_epoch=current_ref,
            local_ts=now_ts,
            offset_s=offset_s,
            utc_time=utc_iso(current_ref),
            age_s=clamped_age,
            monotonic_ts=sample_mono_ts,
            metadata={
                "decode_state_path": str(path),
                "mtime": round(st.st_mtime, 3),
            },
        )
        self._file_obs["modem_qc"] = _FileObservation(
            signature=signature,
            sample_mono_ts=sample_mono_ts,
            ref_epoch=ref_epoch_at_sample,
            sample=sample,
        )
        return sample

    def _select_gnss_sample(
        self, now_ts: float, mono_ts: Optional[float] = None
    ) -> Optional[TimeSample]:
        candidates = []

        if self._live_gnss_sample is not None:
            s = self._live_gnss_sample
            if mono_ts is not None and s.monotonic_ts is not None:
                age = mono_ts - s.monotonic_ts
                if -MAX_FUTURE_SKEW_S <= age <= self.max_gnss_age_s:
                    clamped_age = max(0.0, age)
                    adjusted_offset = (s.ref_epoch + clamped_age) - now_ts
                    candidates.append(
                        TimeSample(
                            source=s.source,
                            state=s.state,
                            stratum=s.stratum,
                            ref_id=s.ref_id,
                            ref_epoch=s.ref_epoch,
                            local_ts=s.local_ts,
                            offset_s=adjusted_offset,
                            utc_time=s.utc_time,
                            age_s=clamped_age,
                            monotonic_ts=s.monotonic_ts,
                            metadata=dict(s.metadata),
                        )
                    )
            else:
                age = now_ts - s.local_ts
                if -MAX_FUTURE_SKEW_S <= age <= self.max_gnss_age_s:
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
                            monotonic_ts=s.monotonic_ts,
                            metadata=dict(s.metadata),
                        )
                    )

        status_sample = self._read_gnss_file_tracked(
            "gnss_status", self.gnss_status_path, now_ts, mono_ts, is_jsonl=False
        )
        if status_sample is not None:
            candidates.append(status_sample)

        jsonl_sample = self._read_gnss_file_tracked(
            "gnss_jsonl", self.gnss_jsonl_path, now_ts, mono_ts, is_jsonl=True
        )
        if jsonl_sample is not None:
            candidates.append(jsonl_sample)

        if not candidates:
            return None
        # Pick the freshest GNSS reference sample by monotonic/sample age
        candidates.sort(key=lambda item: item.age_s)
        return candidates[0]

    def poll(
        self,
        now_ts: Optional[float] = None,
        monotonic_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Poll all configured time sources and return fused state + RTC holdover."""
        now = time.time() if now_ts is None else float(now_ts)
        if monotonic_ts is not None:
            mono_now: Optional[float] = float(monotonic_ts)
        elif now_ts is None:
            mono_now = time.monotonic()
        else:
            mono_now = None

        step_detected = False
        step_s = 0.0
        if (
            mono_now is not None
            and self._last_poll_wall_ts is not None
            and self._last_poll_mono_ts is not None
        ):
            delta_wall = now - self._last_poll_wall_ts
            delta_mono = mono_now - self._last_poll_mono_ts
            step_s = delta_wall - delta_mono
            if abs(step_s) > CLOCK_STEP_THRESHOLD_S:
                step_detected = True
                self._last_clock_step_s = step_s
                self._last_clock_step_mono_ts = mono_now
                self._clock_step_count += 1

        self._last_poll_wall_ts = now
        if mono_now is not None:
            self._last_poll_mono_ts = mono_now

        rtc_info = self.rtc_monitor.sample(local_ts=now, monotonic_ts=mono_now)

        # 1. Primary: GNSS UTC
        gnss_sample = self._select_gnss_sample(now, mono_ts=mono_now)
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
                "clock_step_detected": step_detected,
                "clock_step_s": round(step_s, 6) if step_detected else 0.0,
                "clock_step_count": self._clock_step_count,
            }

        # 2. Secondary: Modem qc_offset
        modem_sample = self._read_modem_qc_tracked(now, mono_ts=mono_now)
        if modem_sample is not None:
            return {
                "ts": round(now, 3),
                "utc_time": utc_iso(now),
                "state": STATE_LIVE_MODEM_QC,
                "reason": "GNSS absent/unlocked; using secondary modem qc_offset",
                "active_source": modem_sample.source,
                "stratum": 2,
                "ref_id": modem_sample.ref_id,
                "offset_s": round(modem_sample.offset_s, 6),
                "sample": modem_sample,
                "rtc": rtc_info,
                "clock_step_detected": step_detected,
                "clock_step_s": round(step_s, 6) if step_detected else 0.0,
                "clock_step_count": self._clock_step_count,
            }

        # 3. ZERO-MOCK fallback: STANDBY
        return {
            "ts": round(now, 3),
            "utc_time": utc_iso(now),
            "state": STATE_STANDBY,
            "reason": "no fresh GNSS UTC or modem qc_offset source available",
            "active_source": None,
            "stratum": 16,
            "ref_id": "INIT",
            "offset_s": None,
            "sample": None,
            "rtc": rtc_info,
            "clock_step_detected": step_detected,
            "clock_step_s": round(step_s, 6) if step_detected else 0.0,
            "clock_step_count": self._clock_step_count,
        }
