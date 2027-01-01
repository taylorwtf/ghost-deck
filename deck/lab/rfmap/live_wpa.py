"""Dedicated context-managed live wpa_supplicant SCAN_RESULTS sampler for rfmap.

Wraps ``WpaSignalClient`` from ``deck/lab/wifi_motion_lab.py`` with:
- Context-manager lifecycle (``__enter__``, ``__exit__``, idempotent ``close()``)
  to guarantee Unix datagram control socket cleanup on every exit path.
- Rate-limited active ``SCAN`` triggering before ``SCAN_RESULTS`` queries so
  production ``rf_collector.py`` is never starved.
- Bounded per-BSSID sliding window (``collections.deque`` with fixed ``maxlen``,
  maximum sample age, and tracked-BSSID cap) to compute real measured
  ``rssi_dbm`` and ``variance_dbm2`` within the 350 MB RSS budget.
- Strict ZERO-MOCK semantics: ``WPA_SOCKET_MOUNT_MISSING``,
  ``WPA_CTRL_UNRESPONSIVE``, and ``WPA_CTRL_TRUNCATED`` (or empty/invalid scan
  results) return missing RF input so ``RoomOccupancyScorer`` emits ``STANDBY``
  (``NO_RF_INPUT``), and variance is ``0.0`` whenever fewer than two real
  samples exist.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from deck.lab.wifi_motion_lab import (
    BssidRollingStats,
    DEFAULT_BSSID_MAX_TRACKED,
    DEFAULT_BSSID_WINDOW_MAX_AGE_S,
    DEFAULT_BSSID_WINDOW_MAX_SAMPLES,
    DEFAULT_SCAN_INTERVAL_S,
    FATAL_WPA_SCAN_ERRORS,
    RssiSampler,
    WpaSignalClient,
)

try:
    from deck.lab.validation import (
        require_int,
        require_non_negative_float,
        require_positive_float,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = Path(__file__).resolve().parent.parent
    if str(_lab_dir) not in sys.path:
        sys.path.append(str(_lab_dir))
    from validation import (  # type: ignore
        require_int,
        require_non_negative_float,
        require_positive_float,
    )

DEFAULT_MIN_SCAN_INTERVAL_S = 2.0
DEFAULT_SCAN_SETTLE_S = 1.5
DEFAULT_WINDOW_MAX_SAMPLES = DEFAULT_BSSID_WINDOW_MAX_SAMPLES
DEFAULT_WINDOW_MAX_AGE_S = DEFAULT_BSSID_WINDOW_MAX_AGE_S
DEFAULT_MAX_TRACKED_BSSIDS = DEFAULT_BSSID_MAX_TRACKED
DEFAULT_ONCE_SAMPLES = 3
DEFAULT_ONCE_INTERVAL_S = DEFAULT_MIN_SCAN_INTERVAL_S

FATAL_WPA_ERRORS = FATAL_WPA_SCAN_ERRORS


class LiveWpaSampler:
    """Context-managed live ``wpa_supplicant`` sampler backed by ``RssiSampler``."""

    def __init__(
        self,
        *,
        sock_path: Optional[str] = None,
        min_scan_interval_s: float = DEFAULT_MIN_SCAN_INTERVAL_S,
        scan_settle_s: float = DEFAULT_SCAN_SETTLE_S,
        window_max_samples: int = DEFAULT_WINDOW_MAX_SAMPLES,
        window_max_age_s: float = DEFAULT_WINDOW_MAX_AGE_S,
        max_tracked_bssids: int = DEFAULT_MAX_TRACKED_BSSIDS,
        client: Optional[Any] = None,
        monotonic_fn: Callable[[], float] = time.monotonic,
        time_fn: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.sock_path = sock_path
        self.min_scan_interval_s = require_non_negative_float(
            min_scan_interval_s, "min_scan_interval_s"
        )
        self.scan_settle_s = require_non_negative_float(
            scan_settle_s, "scan_settle_s"
        )
        self.window_max_samples = require_int(
            window_max_samples, "window_max_samples", min_value=1
        )
        self.window_max_age_s = require_positive_float(
            window_max_age_s, "window_max_age_s"
        )
        self.max_tracked_bssids = require_int(
            max_tracked_bssids, "max_tracked_bssids", min_value=1
        )

        self._client: Any = (
            client if client is not None else WpaSignalClient(sock_path=sock_path)
        )
        self._rolling_stats = BssidRollingStats(
            max_samples=self.window_max_samples,
            max_age_s=self.window_max_age_s,
            max_tracked_bssids=self.max_tracked_bssids,
        )
        self._rssi_sampler = RssiSampler(
            wpa_client=self._client,
            scan_interval_s=(
                self.min_scan_interval_s
                if self.min_scan_interval_s > 0.0
                else DEFAULT_SCAN_INTERVAL_S
            ),
            monotonic_fn=monotonic_fn,
            rolling_stats=self._rolling_stats,
        )
        self._monotonic = monotonic_fn
        self._time = time_fn
        self._sleep = sleep_fn

        self._last_fresh_scan_ts: Optional[float] = None
        self._last_obs: Optional[Dict[str, Dict[str, float]]] = None
        self._windows: Dict[str, Deque[Tuple[float, float]]] = self._rolling_stats.windows
        self.last_error: Optional[str] = None

    @property
    def client(self) -> Any:
        return self._client

    @property
    def rssi_sampler(self) -> RssiSampler:
        return self._rssi_sampler

    @property
    def closed(self) -> bool:
        return self._rssi_sampler.closed

    def close(self) -> None:
        """Close the underlying wpa_supplicant control socket idempotently."""
        self._rssi_sampler.close()

    def __enter__(self) -> "LiveWpaSampler":
        self._rssi_sampler.__enter__()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._rssi_sampler.__exit__(exc_type, exc, tb)

    def fetch_scan_rows(
        self,
    ) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str], bool]:
        """Trigger a rate-limited SCAN, wait for settlement, and query SCAN_RESULTS.

        Returns ``(rows, error, fresh_scan)``. When a scan is skipped within
        ``min_scan_interval_s``, returns ``(None, None, False)`` without
        reading stale cached results.
        """
        reading, err = self._rssi_sampler.sample_multi_bssid(
            min_scan_interval_s=self.min_scan_interval_s,
            scan_settle_s=self.scan_settle_s,
            sleep_fn=self._sleep,
            allow_cached=False,
            fail_on_scan_error=True,
            update_rolling_stats=False,
        )
        if err == "SCAN_INTERVAL_WAIT":
            return None, None, False
        if err is not None:
            self.last_error = err
            return None, err, False

        rows = reading.get("ambient_bssids") if isinstance(reading, dict) else None
        if not rows:
            self.last_error = "WPA_SCAN_RESULTS_EMPTY"
            return None, self.last_error, False

        self.last_error = None
        return rows, None, True

    def sample_frame(self) -> Optional[Dict[str, Any]]:
        """Collect one fresh raw multi-BSSID frame for ``calibrate.py``."""
        rows, err, fresh = self.fetch_scan_rows()
        if err is not None or not fresh or not rows:
            return None
        return {
            "ts": float(self._time()),
            "ambient_bssids": rows,
        }

    def sample_observations(
        self,
    ) -> Tuple[Optional[Dict[str, Dict[str, float]]], Optional[float]]:
        """Collect one live scan and return sliding-window mean & variance per BSSID."""
        reading, err = self._rssi_sampler.sample_multi_bssid(
            min_scan_interval_s=self.min_scan_interval_s,
            scan_settle_s=self.scan_settle_s,
            sleep_fn=self._sleep,
            allow_cached=False,
            fail_on_scan_error=True,
            update_rolling_stats=True,
        )
        if err == "SCAN_INTERVAL_WAIT":
            return self._last_obs, self._last_fresh_scan_ts
        if err is not None:
            self.last_error = err
            if err in FATAL_WPA_ERRORS:
                return None, None
            return self._last_obs, self._last_fresh_scan_ts

        rows = reading.get("ambient_bssids") if isinstance(reading, dict) else None
        if not rows:
            self.last_error = "WPA_SCAN_RESULTS_EMPTY"
            return self._last_obs, self._last_fresh_scan_ts

        obs = reading.get("bssid_stats") if isinstance(reading, dict) else None
        if not obs:
            self.last_error = "WPA_NO_VALID_RSSI"
            return self._last_obs, self._last_fresh_scan_ts

        now_ts = float(self._time())
        self.last_error = None
        self._last_obs = obs
        self._last_fresh_scan_ts = now_ts
        return obs, now_ts

    def sample_burst(
        self,
        *,
        samples: int = DEFAULT_ONCE_SAMPLES,
        interval_s: float = DEFAULT_ONCE_INTERVAL_S,
    ) -> Tuple[Optional[Dict[str, Dict[str, float]]], Optional[float]]:
        """Collect a bounded multi-sample burst for ``worker.py --once``."""
        count = require_int(samples, "samples", min_value=1)
        delay = require_non_negative_float(interval_s, "interval_s")
        if self.min_scan_interval_s > 0.0:
            delay = max(delay, self.min_scan_interval_s)
        latest_obs: Optional[Dict[str, Dict[str, float]]] = None
        latest_ts: Optional[float] = None

        for idx in range(count):
            obs, sample_ts = self.sample_observations()
            if self.last_error in FATAL_WPA_ERRORS:
                return None, None
            if obs is not None and sample_ts is not None:
                latest_obs = obs
                latest_ts = sample_ts
            if idx + 1 < count and delay > 0.0:
                self._sleep(delay)

        return latest_obs, latest_ts

    def __call__(
        self,
    ) -> Tuple[Optional[Dict[str, Dict[str, float]]], Optional[float]]:
        return self.sample_observations()
