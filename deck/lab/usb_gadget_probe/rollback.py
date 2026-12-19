"""Stage 2 baseline snapshot, profile application, and deadman-switch rollback.

Handles legacy ``/sys/class/android_usb/android0/`` writes and guarantees
idempotent restoration of baseline ``functions``, ``idVendor``, ``idProduct``,
and ``enable`` on timer expiry, ``SIGTERM``, ``SIGINT``, or error.
"""

from __future__ import annotations

import dataclasses
import errno
import os
import threading
import time
from typing import Dict, List, Optional, Tuple

from . import DEFAULT_DURATION_SECONDS, MAX_DURATION_SECONDS
from .inventory import read_sysfs_attr


@dataclasses.dataclass(frozen=True)
class BaselineSnapshot:
    """Pre-probe USB gadget attributes captured before any sysfs write."""

    functions: Optional[str]
    idVendor: Optional[str]
    idProduct: Optional[str]
    enable: Optional[str]
    sys_usb_config: Optional[str]

    def to_dict(self) -> Dict[str, Optional[str]]:
        return {
            "functions": self.functions,
            "idVendor": self.idVendor,
            "idProduct": self.idProduct,
            "enable": self.enable,
            "sys.usb.config": self.sys_usb_config,
        }


def capture_baseline(
    sysfs_root: str,
    sys_usb_config: Optional[str] = None,
) -> BaselineSnapshot:
    """Snapshot baseline attributes from ``sysfs_root`` before any write."""
    functions, _ = read_sysfs_attr(os.path.join(sysfs_root, "functions"))
    id_vendor, _ = read_sysfs_attr(os.path.join(sysfs_root, "idVendor"))
    id_product, _ = read_sysfs_attr(os.path.join(sysfs_root, "idProduct"))
    enable, _ = read_sysfs_attr(os.path.join(sysfs_root, "enable"))
    return BaselineSnapshot(
        functions=functions,
        idVendor=id_vendor,
        idProduct=id_product,
        enable=enable,
        sys_usb_config=sys_usb_config,
    )


def write_sysfs_attr(sysfs_root: str, name: str, value: str) -> None:
    """Write a value to a single android_usb sysfs attribute."""
    path = os.path.join(sysfs_root, name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(f"{value}\n")
        fh.flush()


def is_permission_error(exc: BaseException) -> bool:
    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, OSError) and exc.errno in (errno.EACCES, errno.EPERM):
        return True
    return False


def apply_gadget_profile(
    sysfs_root: str,
    profile: str,
) -> Tuple[bool, int, Optional[str]]:
    """Apply a composite profile to legacy ``android_usb`` sysfs.

    Writes ``enable=0``, then ``functions=<profile>``, then ``enable=1``.
    Returns ``(applied_ok, writes_performed, error_message)``.
    Raises ``PermissionError`` if the first write is denied.
    """
    writes = 0
    write_sysfs_attr(sysfs_root, "enable", "0")
    writes += 1
    try:
        write_sysfs_attr(sysfs_root, "functions", profile)
        writes += 1
        write_sysfs_attr(sysfs_root, "enable", "1")
        writes += 1
        return True, writes, None
    except OSError as exc:
        return False, writes, f"{exc.__class__.__name__}: {exc}"


def restore_baseline(
    sysfs_root: str,
    baseline: BaselineSnapshot,
) -> Dict[str, object]:
    """Restore saved ``functions``, ``idVendor``, ``idProduct``, and ``enable``.

    Always attempts every baseline attribute even if an earlier write fails so
    the gadget control plane has the highest chance of returning to baseline.
    """
    t0 = time.monotonic()
    restored_attrs: List[str] = []
    errors: Dict[str, str] = {}

    steps: List[Tuple[str, Optional[str]]] = [
        ("enable", "0"),
        ("functions", baseline.functions),
        ("idVendor", baseline.idVendor),
        ("idProduct", baseline.idProduct),
        ("enable", baseline.enable if baseline.enable is not None else "1"),
    ]

    for attr, val in steps:
        if val is None:
            continue
        try:
            write_sysfs_attr(sysfs_root, attr, val)
            restored_attrs.append(f"{attr}={val}")
        except OSError as exc:
            errors[attr] = exc.strerror or str(exc)

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    return {
        "succeeded": len(errors) == 0,
        "elapsed_ms": elapsed_ms,
        "restored_writes": restored_attrs,
        "errors": errors,
    }


def clamp_duration(duration: float) -> Tuple[float, bool]:
    """Validate and cap Stage 2 probe duration to ``MAX_DURATION_SECONDS``."""
    if duration <= 0:
        raise ValueError(f"duration must be positive, got {duration}")
    if duration > MAX_DURATION_SECONDS:
        return float(MAX_DURATION_SECONDS), True
    return float(duration), False


class DeadmanSwitch:
    """Independent rollback timer with idempotent, thread-safe restoration.

    Ensures ``restore_baseline`` executes at most once regardless of whether
    expiry, ``SIGTERM``, ``SIGINT``, error, or normal exit triggers it first.
    """

    def __init__(
        self,
        sysfs_root: str,
        baseline: BaselineSnapshot,
        duration_seconds: float = DEFAULT_DURATION_SECONDS,
    ) -> None:
        self.sysfs_root = sysfs_root
        self.baseline = baseline
        self.effective_duration, self.duration_capped = clamp_duration(duration_seconds)
        self.stop_event = threading.Event()
        self._lock = threading.Lock()
        self._timer: Optional[threading.Timer] = None
        self._armed = False
        self._restored = False
        self.trigger: Optional[str] = None
        self.rollback_result: Optional[Dict[str, object]] = None

    def arm(self) -> None:
        """Start the independent daemon rollback timer."""
        with self._lock:
            if self._armed:
                return
            self._armed = True
            self._timer = threading.Timer(self.effective_duration, self._on_timeout)
            self._timer.daemon = True
            self._timer.start()

    def _on_timeout(self) -> None:
        self.trigger_rollback("TIMEOUT")

    def request_stop(self, reason: str) -> None:
        """Signal the probe loop to stop immediately and record the trigger."""
        with self._lock:
            if self.trigger is None:
                self.trigger = reason
        self.stop_event.set()

    def trigger_rollback(self, reason: str) -> Dict[str, object]:
        """Idempotently restore baseline and cancel the timer."""
        with self._lock:
            if self.trigger is None:
                self.trigger = reason
            self.stop_event.set()
            if self._timer is not None:
                self._timer.cancel()
            if not self._restored:
                self.rollback_result = restore_baseline(self.sysfs_root, self.baseline)
                self._restored = True
            assert self.rollback_result is not None
            return self.rollback_result

    def cancel(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
