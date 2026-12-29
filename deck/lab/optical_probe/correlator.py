"""Read-only tailer for ``watchdog_state.json`` and RF-to-optical correlator.

Tails ``/data/adb/edge-core/watchdog_state.json`` in read-only mode (never
modifies production files), filters for ``deck/rf_watchdog.py`` target alert
rules (``WATCHLIST_SEEN``, ``NEW_BSSID``, ``EVIL_TWIN``, ``NEW_CELL``,
``CELL_RECONFIG``, ``PAGING_SPIKE``), deduplicates seen alerts with bounded
memory, and correlates each new alert with the matching optical witness window.
"""

from __future__ import annotations

import collections
import datetime
import hashlib
import json
import math
import os
import re
import time
from typing import Any, Deque, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from deck.lab.optical_probe import (
    DEFAULT_WATCHDOG_STATE,
    STATUS_LIVE,
    STATUS_STANDBY,
    TARGET_ALERT_RULES,
)

DEFAULT_CORRELATION_WINDOW_SEC = 15.0
DEFAULT_SAMPLE_BUFFER_MAX = 600
DEFAULT_SEEN_ALERTS_MAX = 1024

_COMPACT_TZ_RE = re.compile(r"(?<=\d)([+-]\d{2})(\d{2})$")


def _parse_finite_float(value: Any) -> Optional[float]:
    """Return ``float(value)`` for finite non-boolean numbers, else ``None``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        parsed = float(value)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def parse_alert_timestamp(raw_ts: Any) -> Optional[float]:
    """Parse ``rf_watchdog.py`` ISO-8601 timestamp or numeric Unix epoch."""
    if isinstance(raw_ts, bool) or raw_ts is None:
        return None
    if isinstance(raw_ts, (int, float)):
        val = float(raw_ts)
        return val if math.isfinite(val) and val >= 0.0 else None
    if not isinstance(raw_ts, str):
        return None
    text = raw_ts.strip()
    if not text:
        return None
    try:
        val = float(text)
        return val if math.isfinite(val) and val >= 0.0 else None
    except ValueError:
        pass
    # Normalize trailing 'Z' and compact '+HHMM'/'-HHMM' offsets for Python <3.11 compatibility
    if text.endswith(("Z", "z")):
        iso = text[:-1] + "+00:00"
    else:
        iso = _COMPACT_TZ_RE.sub(r"\1:\2", text)
    try:
        dt = datetime.datetime.fromisoformat(iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return time.mktime(dt.timetuple()) + dt.microsecond / 1_000_000.0
    return dt.timestamp()


def alert_fingerprint(alert: Dict[str, Any]) -> str:
    """Stable deduplication key for a ``rf_watchdog.py`` alert dictionary."""
    parts = [
        str(alert.get("rule") or ""),
        str(alert.get("ts") or ""),
        str(alert.get("key") or ""),
        str(alert.get("data") or ""),
        str(alert.get("msg") or ""),
    ]
    raw = "|".join(parts).encode("utf-8", "replace")
    return hashlib.sha1(raw).hexdigest()[:16]


class WatchdogAlertTailer:
    """Read-only tailer for ``/data/adb/edge-core/watchdog_state.json``."""

    def __init__(
        self,
        path: str = DEFAULT_WATCHDOG_STATE,
        *,
        target_rules: Sequence[str] = TARGET_ALERT_RULES,
        max_seen: int = DEFAULT_SEEN_ALERTS_MAX,
        seed_on_init: bool = False,
        min_epoch_ts: Optional[float] = None,
    ) -> None:
        self.path = path
        self.target_rules: Set[str] = set(target_rules)
        self.max_seen = max(64, int(max_seen))
        self.min_epoch_ts: Optional[float] = (
            float(min_epoch_ts) if min_epoch_ts is not None else None
        )
        self._seen_order: Deque[str] = collections.deque()
        self._seen_set: Set[str] = set()
        self.last_status: str = "UNPOLLED"
        self.last_error: Optional[str] = None
        if seed_on_init:
            self._seed_existing_alerts()

    def _seed_existing_alerts(self) -> None:
        if not os.path.isfile(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                doc = json.load(fh)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return
        if not isinstance(doc, dict):
            return
        raw_alerts = doc.get("alerts")
        if not isinstance(raw_alerts, list):
            return
        for item in raw_alerts:
            if not isinstance(item, dict):
                continue
            rule = str(item.get("rule") or "")
            if rule not in self.target_rules:
                continue
            self._remember(alert_fingerprint(item))

    def _remember(self, fp: str) -> None:
        if fp in self._seen_set:
            return
        self._seen_set.add(fp)
        self._seen_order.append(fp)
        while len(self._seen_order) > self.max_seen:
            evicted = self._seen_order.popleft()
            self._seen_set.discard(evicted)

    def poll_new_alerts(self) -> List[Dict[str, Any]]:
        """Read ``watchdog_state.json`` read-only and return unseen target alerts."""
        if not os.path.isfile(self.path):
            self.last_status = "MISSING"
            self.last_error = "watchdog_state_missing"
            return []

        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                doc = json.load(fh)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            self.last_status = "READ_ERROR"
            self.last_error = str(exc)[:160]
            return []

        if not isinstance(doc, dict):
            self.last_status = "INVALID"
            self.last_error = "watchdog_state_not_object"
            return []

        raw_alerts = doc.get("alerts")
        if not isinstance(raw_alerts, list):
            self.last_status = "OK"
            self.last_error = None
            return []

        self.last_status = "OK"
        self.last_error = None
        fresh_alerts: List[Dict[str, Any]] = []
        for item in raw_alerts:
            if not isinstance(item, dict):
                continue
            rule = str(item.get("rule") or "")
            if rule not in self.target_rules:
                continue
            fp = alert_fingerprint(item)
            if fp in self._seen_set:
                continue
            epoch_ts = parse_alert_timestamp(item.get("ts"))
            self._remember(fp)
            if (
                self.min_epoch_ts is not None
                and epoch_ts is not None
                and epoch_ts < self.min_epoch_ts
            ):
                continue
            enriched = dict(item)
            enriched["_fingerprint"] = fp
            enriched["_epoch_ts"] = epoch_ts
            fresh_alerts.append(enriched)
        return fresh_alerts


class OpticalWitnessCorrelator:
    """Maintains a bounded optical sample buffer and correlates RF alerts."""

    def __init__(
        self,
        *,
        window_sec: float = DEFAULT_CORRELATION_WINDOW_SEC,
        max_samples: int = DEFAULT_SAMPLE_BUFFER_MAX,
    ) -> None:
        parsed_window = _parse_finite_float(window_sec)
        if parsed_window is None:
            raise ValueError(
                f"window_sec must be a finite number, got {window_sec!r}"
            )
        self.window_sec = max(1.0, parsed_window)
        self._samples: Deque[Dict[str, Any]] = collections.deque(
            maxlen=max(16, int(max_samples))
        )
        self._last_live_key: Optional[Tuple[Any, float]] = None

    def add_sample(self, sample: Dict[str, Any]) -> None:
        """Record a compact optical sample dict into the sliding buffer."""
        if sample.get("status") == STATUS_LIVE:
            if sample.get("is_duplicate") is True:
                return
            parsed_ts = _parse_finite_float(sample.get("ts"))
            if parsed_ts is not None:
                live_key = (sample.get("backend"), parsed_ts)
                if live_key == self._last_live_key:
                    return
                self._last_live_key = live_key
        self._samples.append(sample)

    def sample_count(self) -> int:
        return len(self._samples)

    def correlate_alert(
        self,
        alert: Dict[str, Any],
        *,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Link an RF alert to matching live optical samples within ``window_sec``."""
        ts_now = time.time() if now is None else float(now)
        alert_ts = _parse_finite_float(alert.get("_epoch_ts"))
        if alert_ts is None or alert_ts < 0.0:
            alert_ts = parse_alert_timestamp(alert.get("ts"))

        matched_live: List[Tuple[float, Dict[str, Any]]] = []
        seen_live_keys: Set[Tuple[Any, float]] = set()
        if alert_ts is not None:
            for s in self._samples:
                if s.get("status") != STATUS_LIVE:
                    continue
                if s.get("is_duplicate") is True:
                    continue
                s_ts_f = _parse_finite_float(s.get("ts"))
                if s_ts_f is None or s_ts_f < 0.0:
                    continue
                key = (s.get("backend"), s_ts_f)
                if key in seen_live_keys:
                    continue
                delta = s_ts_f - alert_ts
                if abs(delta) <= self.window_sec:
                    seen_live_keys.add(key)
                    matched_live.append((delta, s))

        valid_live: List[Tuple[float, Dict[str, Any]]] = []
        lumas: List[float] = []
        motions: List[float] = []
        for delta, s in matched_live:
            luma_val = _parse_finite_float(s.get("mean_luma"))
            if luma_val is None or not (0.0 <= luma_val <= 255.0):
                continue
            valid_live.append((delta, s))
            lumas.append(luma_val)
            motion_val = _parse_finite_float(s.get("motion_energy"))
            if motion_val is not None and motion_val >= 0.0:
                motions.append(motion_val)

        if valid_live:
            nearest_delta, nearest_sample = min(
                valid_live, key=lambda pair: abs(pair[0])
            )
            optical_window: Dict[str, Any] = {
                "correlated": True,
                "optical_status": STATUS_LIVE,
                "backend": nearest_sample.get("backend"),
                "window_sec": self.window_sec,
                "sample_count": len(valid_live),
                "nearest_sample_ts": nearest_sample.get("ts"),
                "nearest_sample_delta_s": round(nearest_delta, 3),
                "mean_luma": round(sum(lumas) / len(lumas), 4),
                "min_luma": round(min(lumas), 4),
                "max_luma": round(max(lumas), 4),
                "mean_motion_energy": (
                    round(sum(motions) / len(motions), 4) if motions else None
                ),
                "peak_motion_energy": (
                    round(max(motions), 4) if motions else None
                ),
            }
        else:
            last_sample = self._samples[-1] if self._samples else None
            optical_window = {
                "correlated": False,
                "optical_status": (
                    last_sample.get("reason")
                    if last_sample and last_sample.get("status") == STATUS_STANDBY
                    else "STANDBY_NO_SAMPLES_IN_WINDOW"
                ),
                "backend": last_sample.get("backend") if last_sample else None,
                "window_sec": self.window_sec,
                "sample_count": 0,
                "nearest_sample_ts": None,
                "nearest_sample_delta_s": None,
                "mean_luma": None,
                "min_luma": None,
                "max_luma": None,
                "mean_motion_energy": None,
                "peak_motion_energy": None,
            }

        return {
            "record_type": "rf_optical_witness",
            "recorded_ts": round(ts_now, 3),
            "alert": {
                "rule": alert.get("rule"),
                "sev": alert.get("sev"),
                "ts_raw": alert.get("ts"),
                "ts_epoch": round(alert_ts, 3) if alert_ts is not None else None,
                "key": alert.get("key"),
                "data": alert.get("data"),
                "msg": alert.get("msg"),
                "fingerprint": alert.get("_fingerprint") or alert_fingerprint(alert),
            },
            "optical_window": optical_window,
        }


def correlate_batch(
    alerts: Iterable[Dict[str, Any]],
    correlator: OpticalWitnessCorrelator,
    *,
    now: Optional[float] = None,
) -> List[Dict[str, Any]]:
    return [correlator.correlate_alert(a, now=now) for a in alerts]
