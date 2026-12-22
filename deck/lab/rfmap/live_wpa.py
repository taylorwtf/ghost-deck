"""Dedicated context-managed live wpa_supplicant SCAN_RESULTS sampler for rfmap.

Wraps ``WpaSignalClient`` from ``deck/lab/wifi_motion_lab.py`` with:
- Context-manager lifecycle (``__enter__``, ``__exit__``, idempotent ``close()``)
  to guarantee Unix datagram control socket cleanup on every exit path.
- Rate-limited active ``SCAN`` triggering before ``SCAN_RESULTS`` queries so
  production ``rf_collector.py`` is never starved.
- Bounded per-BSSID sliding window (``collections.deque`` with fixed ``maxlen``,
  maximum sample age, and tracked-BSSID cap) to compute real measured
  ``rssi_dbm`` and ``variance_dbm2`` within the 350 MB RSS budget.
- Strict ZERO-MOCK semantics: ``WPA_SOCKET_MOUNT_MISSING`` and
  ``WPA_CTRL_UNRESPONSIVE`` (or empty/invalid scan results) return missing RF
  input so ``RoomOccupancyScorer`` emits ``STANDBY`` (``NO_RF_INPUT``), and
  variance is ``0.0`` whenever fewer than two real samples exist.
"""

from __future__ import annotations

import collections
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from deck.lab.rfmap.model import is_valid_rssi, normalize_bssid
from deck.lab.wifi_motion_lab import WpaSignalClient

DEFAULT_MIN_SCAN_INTERVAL_S = 2.0
DEFAULT_WINDOW_MAX_SAMPLES = 10
DEFAULT_WINDOW_MAX_AGE_S = 30.0
DEFAULT_MAX_TRACKED_BSSIDS = 64
DEFAULT_ONCE_SAMPLES = 3
DEFAULT_ONCE_INTERVAL_S = 0.5

FATAL_WPA_ERRORS = frozenset(
    {
        "WPA_SOCKET_MOUNT_MISSING",
        "WPA_CTRL_UNRESPONSIVE",
    }
)


class LiveWpaSampler:
    """Context-managed live ``wpa_supplicant`` sampler with bounded RSSI variance window."""

    def __init__(
        self,
        *,
        sock_path: Optional[str] = None,
        min_scan_interval_s: float = DEFAULT_MIN_SCAN_INTERVAL_S,
        window_max_samples: int = DEFAULT_WINDOW_MAX_SAMPLES,
        window_max_age_s: float = DEFAULT_WINDOW_MAX_AGE_S,
        max_tracked_bssids: int = DEFAULT_MAX_TRACKED_BSSIDS,
        client: Optional[Any] = None,
        monotonic_fn: Callable[[], float] = time.monotonic,
        time_fn: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if min_scan_interval_s < 0.0:
            raise ValueError("min_scan_interval_s must be >= 0")
        if window_max_samples < 1:
            raise ValueError("window_max_samples must be >= 1")
        if window_max_age_s <= 0.0:
            raise ValueError("window_max_age_s must be > 0")
        if max_tracked_bssids < 1:
            raise ValueError("max_tracked_bssids must be >= 1")

        self.sock_path = sock_path
        self.min_scan_interval_s = float(min_scan_interval_s)
        self.window_max_samples = int(window_max_samples)
        self.window_max_age_s = float(window_max_age_s)
        self.max_tracked_bssids = int(max_tracked_bssids)

        self._client: Any = (
            client if client is not None else WpaSignalClient(sock_path=sock_path)
        )
        self._monotonic = monotonic_fn
        self._time = time_fn
        self._sleep = sleep_fn

        self._last_scan_mono: Optional[float] = None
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

    def _maybe_trigger_scan(self, now_mono: float) -> Optional[str]:
        """Trigger an active SCAN command if min_scan_interval_s has elapsed."""
        due = (
            self._last_scan_mono is None
            or (now_mono - self._last_scan_mono) >= self.min_scan_interval_s
        )
        if not due:
            return None
        self._last_scan_mono = now_mono
        _ok, scan_err = self._client.trigger_scan()
        if scan_err in FATAL_WPA_ERRORS:
            return scan_err
        return None

    def fetch_scan_rows(
        self,
    ) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
        """Trigger a rate-limited SCAN and query live SCAN_RESULTS rows."""
        now_mono = float(self._monotonic())
        scan_err = self._maybe_trigger_scan(now_mono)
        if scan_err is not None:
            self.last_error = scan_err
            return None, scan_err

        rows, res_err = self._client.query_scan_results()
        if res_err is not None or not rows:
            self.last_error = res_err or "WPA_SCAN_RESULTS_EMPTY"
            return None, self.last_error

        self.last_error = None
        return rows, None

    def sample_frame(self) -> Optional[Dict[str, Any]]:
        """Collect one raw multi-BSSID frame for ``calibrate.py``."""
        rows, err = self.fetch_scan_rows()
        if err is not None or not rows:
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
            oldest = sorted(
                self._windows.items(),
                key=lambda item: item[1][-1][0],
            )[:excess]
            for bssid, _buf in oldest:
                del self._windows[bssid]

    def sample_observations(
        self,
    ) -> Tuple[Optional[Dict[str, Dict[str, float]]], Optional[float]]:
        """Collect one live scan and return sliding-window mean & variance per BSSID."""
        rows, err = self.fetch_scan_rows()
        if err is not None or not rows:
            return None, None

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
            return None, None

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
            return None, None
        return obs, now_ts

    def sample_burst(
        self,
        *,
        samples: int = DEFAULT_ONCE_SAMPLES,
        interval_s: float = DEFAULT_ONCE_INTERVAL_S,
    ) -> Tuple[Optional[Dict[str, Dict[str, float]]], Optional[float]]:
        """Collect a bounded multi-sample burst for ``worker.py --once``."""
        count = max(1, int(samples))
        delay = max(0.0, float(interval_s))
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
