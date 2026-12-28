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
import time
from typing import Any, Callable, Deque, Dict, List, Mapping, Optional, Sequence, Tuple

from deck.lab.rfmap.model import is_valid_rssi, normalize_bssid
from deck.lab.wifi_motion_lab import WpaSignalClient

DEFAULT_MIN_SCAN_INTERVAL_S = 2.0
DEFAULT_SCAN_SETTLE_S = 1.5
DEFAULT_WINDOW_MAX_SAMPLES = 10
DEFAULT_WINDOW_MAX_AGE_S = 30.0
DEFAULT_MAX_TRACKED_BSSIDS = 64
DEFAULT_ONCE_SAMPLES = 3
DEFAULT_ONCE_INTERVAL_S = DEFAULT_MIN_SCAN_INTERVAL_S

FATAL_WPA_ERRORS = frozenset(
    {
        "WPA_SOCKET_MOUNT_MISSING",
        "WPA_CTRL_UNRESPONSIVE",
        "WPA_CTRL_TRUNCATED",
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
        if min_scan_interval_s < 0.0:
            raise ValueError("min_scan_interval_s must be >= 0")
        if scan_settle_s < 0.0:
            raise ValueError("scan_settle_s must be >= 0")
        if window_max_samples < 1:
            raise ValueError("window_max_samples must be >= 1")
        if window_max_age_s <= 0.0:
            raise ValueError("window_max_age_s must be > 0")
        if max_tracked_bssids < 1:
            raise ValueError("max_tracked_bssids must be >= 1")

        self.sock_path = sock_path
        self.min_scan_interval_s = float(min_scan_interval_s)
        self.scan_settle_s = float(scan_settle_s)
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

    @staticmethod
    def _deduplicate_scan_rows(rows: Sequence[Any]) -> List[Dict[str, Any]]:
        """Normalize BSSIDs and keep only the strongest valid RSSI row per scan."""
        best_rows: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            bssid = normalize_bssid(row.get("bssid"))
            rssi = row.get("rssi_dbm")
            if bssid and is_valid_rssi(rssi):
                val = float(rssi)
                prev = best_rows.get(bssid)
                if prev is None or val > prev[0]:
                    normalized_row = dict(row)
                    normalized_row["bssid"] = bssid
                    normalized_row["rssi_dbm"] = val
                    best_rows[bssid] = (val, normalized_row)
        return [entry[1] for entry in best_rows.values()]

    def sample_frame(self) -> Optional[Dict[str, Any]]:
        """Collect one fresh deduplicated multi-BSSID frame for ``calibrate.py``."""
        rows, err, fresh = self.fetch_scan_rows()
        if err is not None or not fresh or not rows:
            return None
        deduped_rows = self._deduplicate_scan_rows(rows)
        if not deduped_rows:
            self.last_error = "WPA_NO_VALID_RSSI"
            return None
        return {
            "ts": float(self._time()),
            "ambient_bssids": deduped_rows,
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
        deduped_rows = self._deduplicate_scan_rows(rows)
        if not deduped_rows:
            self.last_error = "WPA_NO_VALID_RSSI"
            return self._last_obs, self._last_fresh_scan_ts

        cutoff = now_mono - self.window_max_age_s
        obs: Dict[str, Dict[str, float]] = {}
        for row in deduped_rows:
            bssid = row["bssid"]
            rssi_val = row["rssi_dbm"]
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
        count = max(1, int(samples))
        delay = max(0.0, float(interval_s))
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
