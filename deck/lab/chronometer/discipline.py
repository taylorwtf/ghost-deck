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
from typing import Any, Dict, Optional, Tuple

from . import STATE_LIVE_GNSS
from .capabilities import (
    ADJ_OFFSET_SINGLESHOT,
    CLOCK_REALTIME,
    Timex,
    load_libc,
)
from .io_utils import errno_name
from .sources import TimeSample

DEFAULT_DEADBAND_S = 0.001  # 1 ms deadband
DEFAULT_MAX_SLEW_S = 0.5  # 500 ms max per-pass kernel ADJ_OFFSET_SINGLESHOT slew


class ClockDiscipliner:
    """Opt-in smooth clock discipliner with automatic EPERM read-only fallback."""

    def __init__(
        self,
        apply_enabled: bool,
        capabilities: Dict[str, Any],
        libc: Optional[Any] = None,
        deadband_s: float = DEFAULT_DEADBAND_S,
        max_slew_s: float = DEFAULT_MAX_SLEW_S,
    ) -> None:
        self.apply_enabled = bool(apply_enabled)
        self.capabilities = capabilities
        self.deadband_s = float(deadband_s)
        self.max_slew_s = float(max_slew_s)
        self._libc = libc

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
        self._last_sample_key: Optional[Tuple[Any, ...]] = None
        self._last_sample_slew_us: int = 0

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

    def apply(self, sample: Optional[TimeSample]) -> Dict[str, Any]:
        """Evaluate ``sample`` and either record telemetry or apply bounded slew."""
        if sample is None:
            self.last_action = "standby_noop"
            self.last_slew_us = 0
            self.sample_slew_us = 0
            return self.status()

        if sample.state != STATE_LIVE_GNSS:
            self.last_action = "readonly_untrusted_source"
            self.last_slew_us = 0
            self.sample_slew_us = 0
            return self.status()

        if not self.apply_enabled:
            self.last_action = "readonly_apply_disabled"
            self.last_slew_us = 0
            self.sample_slew_us = 0
            return self.status()

        if not self.can_discipline:
            self.last_action = "readonly_capability_missing"
            self.last_slew_us = 0
            self.sample_slew_us = 0
            return self.status()

        if self.eperm_latched:
            self.last_action = "readonly_eperm_latched"
            self.last_slew_us = 0
            self.sample_slew_us = 0
            return self.status()

        sample_key = self._sample_key(sample)
        if sample_key == self._last_sample_key:
            self.last_action = "duplicate_sample_noop"
            self.last_slew_us = 0
            self.sample_slew_us = self._last_sample_slew_us
            return self.status()

        offset_s = float(sample.offset_s)
        if abs(offset_s) < self.deadband_s:
            self.last_action = "within_deadband"
            self.last_slew_us = 0
            self.sample_slew_us = 0
            return self.status()

        clamped_s = max(-self.max_slew_s, min(self.max_slew_s, offset_s))
        offset_us = int(round(clamped_s * 1_000_000))

        rc, err, syscall_name = self._call_slew_syscall(offset_us)
        if rc < 0:
            err = err or errno.EPERM
            self.last_errno = err
            self.last_errno_name = errno_name(err)
            self.last_slew_us = 0
            self.sample_slew_us = 0
            if err in (errno.EPERM, errno.EACCES, errno.ENOSYS):
                self.eperm_latched = True
                self.last_action = f"fallback_readonly_{self.last_errno_name or err}"
            else:
                self.last_action = f"slew_error_{syscall_name}"
            return self.status()

        self._last_sample_key = sample_key
        self._last_sample_slew_us = offset_us
        self.applied_count += 1
        self.last_errno = 0
        self.last_errno_name = None
        self.last_slew_us = offset_us
        self.sample_slew_us = offset_us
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
            "last_errno": self.last_errno,
            "last_errno_name": self.last_errno_name,
        }
