"""Safe, opt-in kernel clock discipline via ``clock_adjtime(2)`` / ``adjtimex(2)``.

Discipline policy:
- Strictly disabled unless ``DECK_LAB_CHRONOMETER_APPLY=1`` AND the startup
  capability probe confirmed ``can_discipline=True`` (``CAP_SYS_TIME`` +
  ``adjtimex(2)`` or ``clock_adjtime(2)`` permitted).
- Prefers smooth single-shot kernel slewing (``ADJ_OFFSET_SINGLESHOT``, clamped
  to ``±max_slew_s``) over coarse ``/bin/date -u -s`` steps.
- If the kernel or Android seccomp returns ``EPERM``, ``EACCES``, or ``ENOSYS``,
  latches read-only telemetry mode immediately so blocked syscalls are never
  retried in a loop, recording exact ``errno``.
"""

from __future__ import annotations

import ctypes
import errno
import math
from typing import Any, Callable, Dict, Optional, Tuple

from . import STATE_LIVE_GNSS
from .capabilities import (
    ADJ_OFFSET_SINGLESHOT,
    ADJ_OFFSET_SS_READ,
    CLOCK_REALTIME,
    Timex,
    load_libc,
)
from .io_utils import errno_name
from .sources import TimeSample, monotonic_raw_now

DEFAULT_DEADBAND_S = 0.001  # 1 ms deadband
DEFAULT_MAX_SLEW_S = 0.5  # 500 ms max per-pass kernel ADJ_OFFSET_SINGLESHOT slew
DEFAULT_SLEW_RATE_PPM = 500.0  # Linux ADJ_OFFSET_SINGLESHOT slews at 500 ppm (500 us/s)


def _is_finite_number(val: Any) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    return math.isfinite(float(val))


class ClockDiscipliner:
    """Opt-in smooth clock discipliner with automatic EPERM read-only fallback."""

    def __init__(
        self,
        apply_enabled: bool,
        capabilities: Dict[str, Any],
        libc: Optional[Any] = None,
        deadband_s: float = DEFAULT_DEADBAND_S,
        max_slew_s: float = DEFAULT_MAX_SLEW_S,
        monotonic_fn: Callable[[], float] = monotonic_raw_now,
    ) -> None:
        if not _is_finite_number(deadband_s) or float(deadband_s) < 0.0:
            raise ValueError("deadband_s must be a finite non-negative number")
        if not _is_finite_number(max_slew_s) or float(max_slew_s) <= 0.0:
            raise ValueError("max_slew_s must be a finite positive number")
        self.apply_enabled = bool(apply_enabled)
        self.capabilities = capabilities
        self.deadband_s = float(deadband_s)
        self.max_slew_s = float(max_slew_s)
        self._libc = libc
        self._monotonic_fn = monotonic_fn

        self.can_discipline = bool(capabilities.get("can_discipline"))
        self.prefer_clock_adjtime = bool(
            (capabilities.get("clock_adjtime") or {}).get("supported")
        )
        self.prefer_adjtimex = bool(
            (capabilities.get("adjtimex") or {}).get("supported")
        )

        self.eperm_latched = False
        self.applied_count = 0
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

    @property
    def mode(self) -> str:
        if self.apply_enabled and self.can_discipline and not self.eperm_latched:
            return "slew"
        return "readonly"

    def _call_slew_syscall(self, offset_us: int) -> tuple[int, int, str]:
        lib = load_libc() if self._libc is None else self._libc
        if lib is None:
            return -1, errno.ENOSYS, "none"

        tx = Timex()
        tx.modes = ADJ_OFFSET_SINGLESHOT
        tx.offset = int(offset_us)

        ctypes.set_errno(0)
        if self.prefer_clock_adjtime and hasattr(lib, "clock_adjtime"):
            rc = int(lib.clock_adjtime(ctypes.c_int(CLOCK_REALTIME), ctypes.byref(tx)))
            err = ctypes.get_errno() if rc < 0 else 0
            return rc, err, "clock_adjtime"

        if self.prefer_adjtimex and hasattr(lib, "adjtimex"):
            rc = int(lib.adjtimex(ctypes.byref(tx)))
            err = ctypes.get_errno() if rc < 0 else 0
            return rc, err, "adjtimex"

        return -1, errno.ENOSYS, "none"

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
        """Evaluate ``sample`` and either record telemetry or apply bounded slew."""
        if sample is None:
            self.last_action = "standby_noop"
            self._refresh_active_slew_progress(commit_if_drained=True)
            self._reset_sample_slew_telemetry()
            return self.status()

        if sample.state != STATE_LIVE_GNSS:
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

        if not (
            _is_finite_number(sample.offset_s)
            and _is_finite_number(sample.local_ts)
            and _is_finite_number(sample.ref_epoch)
        ):
            self.last_action = "invalid_offset_noop"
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

        offset_s = float(sample.offset_s)
        if abs(offset_s) < self.deadband_s:
            self.last_action = "within_deadband"
            self._refresh_active_slew_progress(commit_if_drained=True)
            self._reset_sample_slew_telemetry()
            return self.status()

        clamped_s = max(-self.max_slew_s, min(self.max_slew_s, offset_s))
        offset_us = int(round(clamped_s * 1_000_000))

        # Finalize prior active kernel slew progress before ADJ_OFFSET_SINGLESHOT
        # overwrites any remaining singleshot offset in the kernel.
        self._refresh_active_slew_progress(commit_if_drained=False)

        rc, err, syscall_name = self._call_slew_syscall(offset_us)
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
        self._last_slew_mono = float(self._monotonic_fn())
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
            "last_action": self.last_action,
            "last_slew_us": self.last_slew_us,
            "sample_slew_us": self.sample_slew_us,
            "absorbed_slew_us": self.absorbed_slew_us,
            "remaining_slew_us": self.remaining_slew_us,
            "cumulative_absorbed_slew_us": self.cumulative_absorbed_slew_us,
            "last_errno": self.last_errno,
            "last_errno_name": self.last_errno_name,
        }
