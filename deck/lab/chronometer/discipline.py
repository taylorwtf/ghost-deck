"""Safe, opt-in kernel clock discipline via ``clock_adjtime(2)`` / ``adjtimex(2)``.

Discipline policy:
- Strictly disabled unless ``DECK_LAB_CHRONOMETER_APPLY=1`` AND the startup
  capability probe confirmed ``can_discipline=True`` (``CAP_SYS_TIME`` +
  ``adjtimex(2)`` or ``clock_adjtime(2)`` permitted).
- Uses Linux kernel PLL discipline (``ADJ_OFFSET | ADJ_MICRO | ADJ_STATUS |
  ADJ_TIMECONST`` with ``STA_PLL``, clamped to ``±max_slew_s``) with
  source-aware time constants, sample deduplication, and minimum update
  spacing so the kernel learns oscillator drift without over-driving the loop.
- Disarms ``STA_PLL`` and marks ``STA_UNSYNC`` via ``ADJ_STATUS`` on
  ``STANDBY`` transitions and daemon shutdown.
- If the kernel or Android seccomp returns ``EPERM``, ``EACCES``, or ``ENOSYS``,
  latches read-only telemetry mode immediately so blocked syscalls are never
  retried in a loop, recording exact ``errno``.
"""

from __future__ import annotations

import ctypes
import errno
from typing import Any, Callable, Dict, Optional, Tuple

from . import STATE_LIVE_GNSS, STATE_LIVE_MODEM_QC
from .capabilities import (
    ADJ_MICRO,
    ADJ_OFFSET,
    ADJ_OFFSET_SS_READ,
    ADJ_STATUS,
    ADJ_TIMECONST,
    CLOCK_REALTIME,
    STA_PLL,
    STA_UNSYNC,
    Timex,
    load_libc,
)
from .io_utils import errno_name
from .sources import TimeSample, monotonic_raw_now

DEFAULT_DEADBAND_S = 0.001  # 1 ms deadband
DEFAULT_MAX_SLEW_S = 0.5  # 500 ms max per-pass kernel offset slew
DEFAULT_SLEW_RATE_PPM = 500.0  # Max 500 ppm (500 us/s) kernel slew rate
DEFAULT_PLL_TIME_CONST_GNSS = 2  # Tighter PLL time constant for Stratum 1 GNSS
DEFAULT_PLL_TIME_CONST_SECONDARY = 6  # Slower PLL time constant for coarse secondary sources
DEFAULT_MIN_UPDATE_INTERVAL_S = 16.0  # Minimum seconds between GNSS PLL updates
DEFAULT_MIN_UPDATE_INTERVAL_SECONDARY_S = 32.0  # Minimum seconds between secondary updates
PLL_MODES = ADJ_OFFSET | ADJ_MICRO | ADJ_STATUS | ADJ_TIMECONST


class ClockDiscipliner:
    """Opt-in kernel PLL clock discipliner with automatic EPERM read-only fallback."""

    def __init__(
        self,
        apply_enabled: bool,
        capabilities: Dict[str, Any],
        libc: Optional[Any] = None,
        deadband_s: float = DEFAULT_DEADBAND_S,
        max_slew_s: float = DEFAULT_MAX_SLEW_S,
        monotonic_fn: Callable[[], float] = monotonic_raw_now,
        min_update_interval_s: float = DEFAULT_MIN_UPDATE_INTERVAL_S,
        gnss_time_constant: int = DEFAULT_PLL_TIME_CONST_GNSS,
        secondary_time_constant: int = DEFAULT_PLL_TIME_CONST_SECONDARY,
        secondary_min_update_interval_s: float = DEFAULT_MIN_UPDATE_INTERVAL_SECONDARY_S,
        allow_secondary_discipline: bool = False,
    ) -> None:
        self.apply_enabled = bool(apply_enabled)
        self.capabilities = capabilities
        self.deadband_s = float(deadband_s)
        self.max_slew_s = float(max_slew_s)
        self._libc = libc
        self._monotonic_fn = monotonic_fn
        self.min_update_interval_s = max(0.0, float(min_update_interval_s))
        self.gnss_time_constant = int(gnss_time_constant)
        self.secondary_time_constant = int(secondary_time_constant)
        self.secondary_min_update_interval_s = max(
            0.0, float(secondary_min_update_interval_s)
        )
        self.allow_secondary_discipline = bool(allow_secondary_discipline)

        self.can_discipline = bool(capabilities.get("can_discipline"))
        self.prefer_clock_adjtime = bool(
            (capabilities.get("clock_adjtime") or {}).get("supported")
        )
        self.prefer_adjtimex = bool(
            (capabilities.get("adjtimex") or {}).get("supported")
        )

        self.eperm_latched = False
        self.applied_count = 0
        self.disarm_count = 0
        self.pll_armed = False
        self.last_time_constant: Optional[int] = None
        self.kernel_freq: Optional[int] = None
        self.kernel_status: Optional[int] = None
        self.last_errno: int = 0
        self.last_errno_name: Optional[str] = None
        self.last_action: str = "init"
        self.last_slew_us: int = 0
        self.sample_slew_us: int = 0
        self.absorbed_slew_us: int = 0
        self.remaining_slew_us: int = 0
        self.cumulative_absorbed_slew_us: int = 0
        self._committed_absorbed_slew_us: int = 0
        self._active_slew_us: int = 0
        self._active_absorbed_slew_us: int = 0
        self._active_remaining_slew_us: int = 0
        self._last_sample_key: Optional[Tuple[Any, ...]] = None
        self._last_sample_slew_us: int = 0
        self._last_slew_mono: Optional[float] = None
        self._last_update_mono: Optional[float] = None

    @staticmethod
    def _sample_key(sample: TimeSample) -> Tuple[Any, ...]:
        """Build a stable deduplication key for ``sample``."""
        if sample.source == "modem_qc":
            meta = sample.metadata or {}
            ts_key = meta.get("qc_offset_ts")
            if ts_key is None:
                ts_key = meta.get("mtime")
            return (sample.source, ts_key, float(sample.offset_s))
        return (sample.source, float(sample.local_ts), float(sample.ref_epoch))

    def _time_constant_for_sample(self, sample: TimeSample) -> int:
        """Select a source-aware kernel PLL time constant (``tx.constant``)."""
        if sample.state == STATE_LIVE_GNSS and int(sample.stratum) <= 1:
            return self.gnss_time_constant
        return self.secondary_time_constant

    def _min_update_interval_for_sample(self, sample: TimeSample) -> float:
        """Select minimum spacing between kernel PLL updates for ``sample``."""
        if sample.state == STATE_LIVE_GNSS and int(sample.stratum) <= 1:
            return self.min_update_interval_s
        return max(self.min_update_interval_s, self.secondary_min_update_interval_s)

    @property
    def mode(self) -> str:
        if self.apply_enabled and self.can_discipline and not self.eperm_latched:
            return "slew"
        return "readonly"

    def _invoke_adjtime(
        self, tx: Timex
    ) -> Tuple[int, int, str, Optional[int], Optional[int]]:
        lib = load_libc() if self._libc is None else self._libc
        if lib is None:
            return -1, errno.ENOSYS, "none", None, None

        ctypes.set_errno(0)
        try:
            if self.prefer_clock_adjtime and hasattr(lib, "clock_adjtime"):
                rc = int(lib.clock_adjtime(ctypes.c_int(CLOCK_REALTIME), ctypes.byref(tx)))
                err = ctypes.get_errno() if rc < 0 else 0
                if rc >= 0:
                    return rc, 0, "clock_adjtime", int(tx.freq), int(tx.status)
                return rc, err, "clock_adjtime", None, None

            if self.prefer_adjtimex and hasattr(lib, "adjtimex"):
                rc = int(lib.adjtimex(ctypes.byref(tx)))
                err = ctypes.get_errno() if rc < 0 else 0
                if rc >= 0:
                    return rc, 0, "adjtimex", int(tx.freq), int(tx.status)
                return rc, err, "adjtimex", None, None
        except OSError as exc:
            err = exc.errno or errno.EPERM
            syscall_name = (
                "clock_adjtime"
                if self.prefer_clock_adjtime and hasattr(lib, "clock_adjtime")
                else "adjtimex"
            )
            return -1, err, syscall_name, None, None

        return -1, errno.ENOSYS, "none", None, None

    def _call_slew_syscall(
        self,
        offset_us: int,
        time_constant: int = DEFAULT_PLL_TIME_CONST_GNSS,
    ) -> Tuple[int, int, str, Optional[int], Optional[int]]:
        tx = Timex()
        tx.modes = PLL_MODES
        tx.status = STA_PLL
        tx.offset = int(offset_us)
        tx.constant = int(time_constant)
        return self._invoke_adjtime(tx)

    def _call_disarm_syscall(
        self,
    ) -> Tuple[int, int, str, Optional[int], Optional[int]]:
        tx = Timex()
        tx.modes = ADJ_STATUS
        tx.status = STA_UNSYNC
        return self._invoke_adjtime(tx)

    def disarm(self, *, force: bool = False) -> Dict[str, Any]:
        """Clear ``STA_PLL`` and set ``STA_UNSYNC`` via ``ADJ_STATUS``.

        Skips syscalls when read-only, capability-missing, ``eperm_latched``,
        or when PLL is not currently armed (unless ``force=True``).
        """
        if not self.apply_enabled or not self.can_discipline or self.eperm_latched:
            return self.status()
        if not self.pll_armed and not force:
            return self.status()

        rc, err, syscall_name, freq, status = self._call_disarm_syscall()
        if rc < 0:
            err = err or errno.EPERM
            self.last_errno = err
            self.last_errno_name = errno_name(err)
            if err in (errno.EPERM, errno.EACCES, errno.ENOSYS):
                self.eperm_latched = True
                self.last_action = f"fallback_readonly_{self.last_errno_name or err}"
            else:
                self.last_action = f"disarm_error_{syscall_name}"
            return self.status()

        self.pll_armed = False
        self.disarm_count += 1
        self.kernel_freq = freq
        self.kernel_status = status
        self.last_errno = 0
        self.last_errno_name = None
        self.last_action = f"disarm_{syscall_name}"
        return self.status()

    def _read_remaining_slew_us(self) -> Optional[int]:
        """Query remaining singleshot kernel offset via ``ADJ_OFFSET_SS_READ``."""
        lib = load_libc() if self._libc is None else self._libc
        if lib is None:
            return None

        tx = Timex()
        tx.modes = ADJ_OFFSET_SS_READ
        tx.offset = 0

        ctypes.set_errno(0)
        try:
            if self.prefer_clock_adjtime and hasattr(lib, "clock_adjtime"):
                rc = int(lib.clock_adjtime(ctypes.c_int(CLOCK_REALTIME), ctypes.byref(tx)))
                return int(tx.offset) if rc >= 0 else None

            if self.prefer_adjtimex and hasattr(lib, "adjtimex"):
                rc = int(lib.adjtimex(ctypes.byref(tx)))
                return int(tx.offset) if rc >= 0 else None
        except OSError:
            return None

        return None

    def _compute_slew_progress(self, commanded_us: int) -> Tuple[int, int]:
        """Return ``(absorbed_slew_us, remaining_slew_us)`` clamped to ``commanded_us``."""
        if commanded_us == 0:
            return 0, 0

        raw_remaining = (
            None if self.eperm_latched else self._read_remaining_slew_us()
        )
        if raw_remaining is not None:
            if commanded_us > 0:
                remaining_us = max(0, min(commanded_us, raw_remaining))
            else:
                remaining_us = min(0, max(commanded_us, raw_remaining))
            absorbed_us = commanded_us - remaining_us
            return absorbed_us, remaining_us

        elapsed_s = 0.0
        if self._last_slew_mono is not None:
            elapsed_s = max(0.0, float(self._monotonic_fn()) - self._last_slew_mono)
        est_mag_us = int(round(elapsed_s * DEFAULT_SLEW_RATE_PPM))
        if commanded_us > 0:
            absorbed_us = min(commanded_us, est_mag_us)
        else:
            absorbed_us = max(commanded_us, -est_mag_us)
        remaining_us = commanded_us - absorbed_us
        return absorbed_us, remaining_us

    def _refresh_active_slew_progress(self, *, commit_if_drained: bool = False) -> None:
        """Update cumulative and remaining slew progress for any active kernel slew."""
        if self._active_slew_us == 0:
            self.cumulative_absorbed_slew_us = self._committed_absorbed_slew_us
            return
        absorbed_us, remaining_us = self._compute_slew_progress(self._active_slew_us)
        self._active_absorbed_slew_us = absorbed_us
        self._active_remaining_slew_us = remaining_us
        self.cumulative_absorbed_slew_us = (
            self._committed_absorbed_slew_us + self._active_absorbed_slew_us
        )
        if commit_if_drained and remaining_us == 0:
            self._committed_absorbed_slew_us = self.cumulative_absorbed_slew_us
            self._active_slew_us = 0
            self._active_absorbed_slew_us = 0
            self._active_remaining_slew_us = 0
            self._last_slew_mono = None

    def _reset_sample_slew_telemetry(self) -> None:
        """Clear per-sample slew fields while preserving active kernel slew tracking."""
        self.last_slew_us = 0
        self.sample_slew_us = 0
        self.absorbed_slew_us = 0
        self.remaining_slew_us = self._active_remaining_slew_us

    def apply(self, sample: Optional[TimeSample]) -> Dict[str, Any]:
        """Evaluate ``sample`` and either record telemetry or apply bounded PLL slew."""
        if sample is None:
            self._refresh_active_slew_progress(commit_if_drained=True)
            self._reset_sample_slew_telemetry()
            if self.pll_armed:
                self.disarm()
                if not self.eperm_latched and not self.last_action.startswith(
                    "disarm_error_"
                ):
                    self.last_action = "standby_noop"
            else:
                self.last_action = "standby_noop"
            return self.status()

        source_allowed = sample.state == STATE_LIVE_GNSS or (
            self.allow_secondary_discipline and sample.state == STATE_LIVE_MODEM_QC
        )
        if not source_allowed:
            self.last_action = "readonly_untrusted_source"
            self._refresh_active_slew_progress(commit_if_drained=True)
            self._reset_sample_slew_telemetry()
            return self.status()

        if not self.apply_enabled:
            self.last_action = "readonly_apply_disabled"
            self._refresh_active_slew_progress(commit_if_drained=True)
            self._reset_sample_slew_telemetry()
            return self.status()

        if not self.can_discipline:
            self.last_action = "readonly_capability_missing"
            self._refresh_active_slew_progress(commit_if_drained=True)
            self._reset_sample_slew_telemetry()
            return self.status()

        if self.eperm_latched:
            self.last_action = "readonly_eperm_latched"
            self._refresh_active_slew_progress(commit_if_drained=True)
            self._reset_sample_slew_telemetry()
            return self.status()

        sample_key = self._sample_key(sample)
        if sample_key == self._last_sample_key:
            self.last_action = "duplicate_sample_noop"
            self.last_slew_us = 0
            self.sample_slew_us = self._last_sample_slew_us
            absorbed_us, remaining_us = self._compute_slew_progress(
                self._last_sample_slew_us
            )
            self.absorbed_slew_us = absorbed_us
            self.remaining_slew_us = remaining_us
            if self._active_slew_us != 0:
                self._active_absorbed_slew_us = absorbed_us
                self._active_remaining_slew_us = remaining_us
                self.cumulative_absorbed_slew_us = (
                    self._committed_absorbed_slew_us + self._active_absorbed_slew_us
                )
            return self.status()

        now_mono = float(self._monotonic_fn())
        min_interval = self._min_update_interval_for_sample(sample)
        if (
            self._last_update_mono is not None
            and min_interval > 0.0
            and (now_mono - self._last_update_mono) < min_interval
        ):
            self.last_action = "rate_limited_noop"
            self._refresh_active_slew_progress(commit_if_drained=True)
            self._reset_sample_slew_telemetry()
            return self.status()

        offset_s = float(sample.offset_s)
        if abs(offset_s) < self.deadband_s:
            self.last_action = "within_deadband"
            self._refresh_active_slew_progress(commit_if_drained=True)
            self._reset_sample_slew_telemetry()
            return self.status()

        clamped_s = max(-self.max_slew_s, min(self.max_slew_s, offset_s))
        offset_us = int(round(clamped_s * 1_000_000))
        time_constant = self._time_constant_for_sample(sample)

        # Finalize prior active kernel slew progress before issuing a new offset.
        self._refresh_active_slew_progress(commit_if_drained=False)

        rc, err, syscall_name, freq, status = self._call_slew_syscall(
            offset_us, time_constant=time_constant
        )
        if rc < 0:
            err = err or errno.EPERM
            self.last_errno = err
            self.last_errno_name = errno_name(err)
            self._reset_sample_slew_telemetry()
            if err in (errno.EPERM, errno.EACCES, errno.ENOSYS):
                self.eperm_latched = True
                self.last_action = f"fallback_readonly_{self.last_errno_name or err}"
            else:
                self.last_action = f"slew_error_{syscall_name}"
            return self.status()

        if self._active_slew_us != 0:
            self._committed_absorbed_slew_us += self._active_absorbed_slew_us
        self._active_slew_us = offset_us
        self._active_absorbed_slew_us = 0
        self._active_remaining_slew_us = offset_us
        self.cumulative_absorbed_slew_us = self._committed_absorbed_slew_us

        self._last_sample_key = sample_key
        self._last_sample_slew_us = offset_us
        self._last_slew_mono = now_mono
        self._last_update_mono = now_mono
        self.pll_armed = True
        self.last_time_constant = time_constant
        self.kernel_freq = freq
        self.kernel_status = status
        self.applied_count += 1
        self.last_errno = 0
        self.last_errno_name = None
        self.last_slew_us = offset_us
        self.sample_slew_us = offset_us
        self.absorbed_slew_us = 0
        self.remaining_slew_us = offset_us
        self.last_action = f"slew_{syscall_name}"
        return self.status()

    def status(self) -> Dict[str, Any]:
        """Return structured discipline state for ``status.json`` and JSONL."""
        return {
            "mode": self.mode,
            "apply_enabled": self.apply_enabled,
            "can_discipline": self.can_discipline,
            "eperm_latched": self.eperm_latched,
            "applied_count": self.applied_count,
            "disarm_count": self.disarm_count,
            "pll_armed": self.pll_armed,
            "time_constant": self.last_time_constant,
            "freq": self.kernel_freq,
            "status": self.kernel_status,
            "last_action": self.last_action,
            "last_slew_us": self.last_slew_us,
            "sample_slew_us": self.sample_slew_us,
            "absorbed_slew_us": self.absorbed_slew_us,
            "remaining_slew_us": self.remaining_slew_us,
            "cumulative_absorbed_slew_us": self.cumulative_absorbed_slew_us,
            "last_errno": self.last_errno,
            "last_errno_name": self.last_errno_name,
        }
