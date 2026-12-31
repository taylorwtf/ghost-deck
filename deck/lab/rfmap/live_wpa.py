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

import collections
import sys
import time
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from deck.lab.rfmap.model import is_valid_rssi, normalize_bssid
from deck.lab.wifi_motion_lab import WpaSignalClient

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
DEFAULT_WINDOW_MAX_SAMPLES = 10
DEFAULT_WINDOW_MAX_AGE_S = 30.0
DEFAULT_MAX_TRACKED_BSSIDS = 256
DEFAULT_ONCE_SAMPLES = 3
DEFAULT_ONCE_INTERVAL_S = DEFAULT_MIN_SCAN_INTERVAL_S

FATAL_WPA_ERRORS = frozenset(
    {
        "WPA_SOCKET_MOUNT_MISSING",
        "WPA_CTRL_UNRESPONSIVE",
        "WPA_CTRL_TRUNCATED",
        "WPA_EMPTY_REPLY",
    }
)


class LiveWpaSampler:
    """Context-managed live ``wpa_supplicant`` sampler with bounded RSSI variance window."""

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
        self._monotonic = monotonic_fn
        self._time = time_fn
        self._sleep = sleep_fn

        self._last_scan_mono: Optional[float] = None
        self._last_fresh_scan_ts: Optional[float] = None
        self._last_obs: Optional[Dict[str, Dict[str, float]]] = None
        self._windows: Dict[str, Deque[Tuple[float, float]]] = {}
        self._closed = False
        self.last_error: Optional[str] = None

    @property
    def client(self) -> Any:
        return self._client

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        """Close the underlying wpa_supplicant control socket idempotently."""
        if self._closed:
            return
        self._closed = True
        if self._client is not None:
            self._client.close()

    def __enter__(self) -> "LiveWpaSampler":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _maybe_trigger_scan(self, now_mono: float) -> Tuple[bool, Optional[str]]:
        """Trigger an active SCAN command if min_scan_interval_s has elapsed.

        Returns ``(triggered, error)`` where ``triggered`` is True only when a
        fresh scan (or in-progress ``FAIL-BUSY`` scan) was accepted.
        """
        due = (
            self._last_scan_mono is None
            or (now_mono - self._last_scan_mono) >= self.min_scan_interval_s
        )
        if not due:
            return False, None
        self._last_scan_mono = now_mono
        ok, scan_err = self._client.trigger_scan()
        if scan_err is not None:
            return False, scan_err
        if not ok:
            return False, "WPA_SCAN_FAIL"
        return True, None

    def fetch_scan_rows(
        self,
    ) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str], bool]:
        """Trigger a rate-limited SCAN, wait for settlement, and query SCAN_RESULTS.

        Returns ``(rows, error, fresh_scan)``. When a scan is skipped within
        ``min_scan_interval_s``, returns ``(None, None, False)`` without
        reading stale cached results.
        """
        now_mono = float(self._monotonic())
        triggered, scan_err = self._maybe_trigger_scan(now_mono)
        if scan_err is not None:
            self.last_error = scan_err
            return None, scan_err, False
        if not triggered:
            return None, None, False

        if self.scan_settle_s > 0.0:
            self._sleep(self.scan_settle_s)

        rows, res_err = self._client.query_scan_results()
        if res_err is not None or not rows:
            self.last_error = res_err or "WPA_SCAN_RESULTS_EMPTY"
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

    def _prune_windows(self, now_mono: float) -> None:
        """Drop expired samples and cap total tracked BSSIDs for bounded RSS."""
        cutoff = now_mono - self.window_max_age_s
        stale_bssids: List[str] = []
        for bssid, buf in self._windows.items():
            while buf and buf[0][0] < cutoff:
                buf.popleft()
            if not buf:
                stale_bssids.append(bssid)
        for bssid in stale_bssids:
            del self._windows[bssid]

        if len(self._windows) > self.max_tracked_bssids:
            excess = len(self._windows) - self.max_tracked_bssids
            evict = sorted(
                self._windows.items(),
                key=lambda item: (
                    item[1][-1][0],
                    sum(x for _t, x in item[1]) / len(item[1]),
                    len(item[1]),
                    item[0],
                ),
            )[:excess]
            for bssid, _buf in evict:
                del self._windows[bssid]

    def sample_observations(
        self,
    ) -> Tuple[Optional[Dict[str, Dict[str, float]]], Optional[float]]:
        """Collect one live scan and return sliding-window mean & variance per BSSID."""
        rows, err, fresh = self.fetch_scan_rows()
        if err is not None:
            if err in FATAL_WPA_ERRORS:
                return None, None
            return self._last_obs, self._last_fresh_scan_ts
        if not fresh or not rows:
            return self._last_obs, self._last_fresh_scan_ts

        now_mono = float(self._monotonic())
        now_ts = float(self._time())

        # Deduplicate within a single scan frame (keep strongest valid RSSI per BSSID)
        frame_rssi: Dict[str, float] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            bssid = normalize_bssid(row.get("bssid"))
            rssi = row.get("rssi_dbm")
            if bssid and is_valid_rssi(rssi):
                val = float(rssi)
                prev = frame_rssi.get(bssid)
                if prev is None or val > prev:
                    frame_rssi[bssid] = val

        if not frame_rssi:
            self.last_error = "WPA_NO_VALID_RSSI"
            return self._last_obs, self._last_fresh_scan_ts

        cutoff = now_mono - self.window_max_age_s
        obs: Dict[str, Dict[str, float]] = {}
        for bssid, rssi_val in frame_rssi.items():
            buf = self._windows.get(bssid)
            if buf is None:
                buf = collections.deque(maxlen=self.window_max_samples)
                self._windows[bssid] = buf
            buf.append((now_mono, rssi_val))
            while buf and buf[0][0] < cutoff:
                buf.popleft()

            n = len(buf)
            if n == 0:
                continue
            mean = sum(x for _t, x in buf) / n
            if n >= 2:
                var = sum((x - mean) ** 2 for _t, x in buf) / n
            else:
                # Strict ZERO-MOCK: never fabricate variance with fewer than 2 real samples
                var = 0.0
            obs[bssid] = {
                "rssi_dbm": mean,
                "variance_dbm2": var,
            }

        self._prune_windows(now_mono)
        if not obs:
            return self._last_obs, self._last_fresh_scan_ts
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
