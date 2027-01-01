#!/usr/bin/env python3
"""Versioned battery-ceiling guard (40%–80% hysteresis) for 24/7 tethered kiosk operation.

Replaces the unversioned missing ``guard.sh`` script inside the isolated
``deck/lab/power_profile/`` lab package behind ``DECK_LAB_POWER_PROFILE=1``.

Safety guarantees:
  - Requires ``DECK_LAB_POWER_PROFILE=1`` (else exits cleanly with ``STANDBY``).
  - Detects missing/unmounted ``/sys`` (else exits cleanly with ``STANDBY``).
  - Acquires a non-blocking ``flock`` lockfile before any PMIC write.
  - Uses ONLY PMIC attributes confirmed writable by Stage 1 ``probe.py``:
    ``charging_enabled``, ``input_suspend``, or ``constant_charge_current_max``.
  - Enters ``STANDBY`` with a clear diagnostic if no writable PMIC node exists.
  - Writes ``/var/log/sentinel/guard.state`` (configurable) in the whitespace-
    delimited format expected by ``deck/deck_server.py:L343``
    (``<state_token> <capacity> <unix_ts>``).
  - Restores the charging-enabled PMIC attribute value (``charge_value``) on
    ``SIGINT``/``SIGTERM`` or daemon exit so charging is never left stuck disabled.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.power_profile import (
    DEFAULT_BATTERY_GUARD_BASELINE_NAME,
    DEFAULT_BATTERY_GUARD_LOCK_NAME,
    DEFAULT_GUARD_STATE_PATH,
    DEFAULT_HIGH_PCT,
    DEFAULT_LOW_PCT,
    ENV_OPT_IN,
    MODULE_NAME,
    STANDBY_LOCK_CONTENTION,
    STANDBY_NO_WRITABLE_PMIC,
    STANDBY_OPT_IN_DISABLED,
    STANDBY_SYSFS_UNAVAILABLE,
    STANDBY_UNREADABLE_TELEMETRY,
    STANDBY_WRITE_ERROR,
    STATUS_OK,
    STATUS_STANDBY,
    lab_runtime_dir,
)
from deck.lab.power_profile.io_utils import (
    LockBusyError,
    SingleInstanceLock,
    append_jsonl,
    atomic_write_json,
    atomic_write_text,
    check_sysfs_available,
    is_opt_in_enabled,
    safe_read_text,
    safe_write_text,
    utc_iso,
    validate_finite_seconds,
)
from deck.lab.power_profile.probe import (
    probe_power_supplies,
    read_battery_telemetry,
)

# Priority order for verified writable PMIC controls
PMIC_SELECTION_PRIORITY: Tuple[str, ...] = (
    "battery/charging_enabled",
    "battery/input_suspend",
    "usb/input_suspend",
    "battery/constant_charge_current_max",
)


_BASELINE_SNAPSHOT_VERSION = 1
_BASELINE_SNAPSHOT_MAX_BYTES = 65536
_CONSTANT_CHARGE_CURRENT_KEY = "battery/constant_charge_current_max"


def _normalize_sysfs_path(path: str) -> str:
    return os.path.normpath(os.path.abspath(path))


def _parse_positive_int_str(value: Any) -> Optional[str]:
    """Return canonical base-10 string for a positive integer or ASCII digit string."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value) if value > 0 else None
    if isinstance(value, str):
        stripped = value.strip()
        if stripped and stripped.isascii() and stripped.isdigit():
            parsed = int(stripped)
            if parsed > 0:
                return str(parsed)
    return None


def resolve_battery_guard_baseline_path(
    *,
    baseline_path: Optional[str] = None,
    out_dir: Optional[str] = None,
    lock_path: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """Resolve the charge-current baseline snapshot path.

    Precedence:
      1. Explicit ``baseline_path``
      2. ``out_dir`` / ``DEFAULT_BATTERY_GUARD_BASELINE_NAME``
      3. Parent directory of ``lock_path`` / ``DEFAULT_BATTERY_GUARD_BASELINE_NAME``
      4. ``lab_runtime_dir(MODULE_NAME, env=env)`` / ``DEFAULT_BATTERY_GUARD_BASELINE_NAME``
    """
    if baseline_path is not None:
        return baseline_path
    if out_dir is not None:
        return os.path.join(out_dir, DEFAULT_BATTERY_GUARD_BASELINE_NAME)
    if lock_path is not None:
        return os.path.join(
            os.path.dirname(os.path.abspath(lock_path)),
            DEFAULT_BATTERY_GUARD_BASELINE_NAME,
        )
    return os.path.join(
        str(lab_runtime_dir(MODULE_NAME, env=env)),
        DEFAULT_BATTERY_GUARD_BASELINE_NAME,
    )


def save_charge_current_baseline(
    baseline_path: str,
    *,
    key: str,
    path: str,
    baseline_value: Any,
) -> Dict[str, Any]:
    """Atomically persist a positive charge-current baseline snapshot before pausing PMIC."""
    parsed = _parse_positive_int_str(baseline_value)
    if parsed is None:
        raise ValueError(
            f"Refusing to persist non-positive charge current baseline: {baseline_value!r}"
        )
    payload: Dict[str, Any] = {
        "version": _BASELINE_SNAPSHOT_VERSION,
        "key": key,
        "path": _normalize_sysfs_path(path),
        "baseline_value": int(parsed),
        "utc": utc_iso(),
    }
    atomic_write_json(baseline_path, payload)
    return payload


def load_charge_current_baseline(
    baseline_path: str,
    *,
    expected_path: str,
    expected_key: str = _CONSTANT_CHARGE_CURRENT_KEY,
) -> Optional[str]:
    """Load and validate a persisted positive charge-current baseline snapshot.

    Returns the positive integer baseline as a string, or ``None`` if missing,
    symlinked, non-regular, corrupt, mismatched, or non-positive.
    """
    if os.path.islink(baseline_path):
        return None

    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK

    fd: Optional[int] = None
    try:
        fd = os.open(baseline_path, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _BASELINE_SNAPSHOT_MAX_BYTES:
            return None
        handle = os.fdopen(fd, "r", encoding="utf-8")
        fd = None
        with handle:
            data = json.load(handle)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    if not isinstance(data, dict):
        return None
    version = data.get("version")
    if isinstance(version, bool) or version != _BASELINE_SNAPSHOT_VERSION:
        return None
    if data.get("key") != expected_key:
        return None
    stored_path = data.get("path")
    if not isinstance(stored_path, str) or not stored_path.strip():
        return None
    if _normalize_sysfs_path(stored_path) != _normalize_sysfs_path(expected_path):
        return None
    return _parse_positive_int_str(data.get("baseline_value"))


def clear_charge_current_baseline(baseline_path: str) -> bool:
    """Best-effort remove a persisted charge-current baseline snapshot."""
    if os.path.islink(baseline_path):
        return False
    try:
        os.unlink(baseline_path)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def select_writable_pmic_control(
    manifest: Mapping[str, Any],
    *,
    saved_charge_current_baseline: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Select the highest-priority PMIC control verified writable by Stage 1 probe."""
    pmic_controls = manifest.get("power_supply", {}).get("pmic_controls", {})
    for key in PMIC_SELECTION_PRIORITY:
        node = pmic_controls.get(key)
        if not node or not node.get("write_eligible"):
            continue
        supply, attr = key.split("/", 1)
        baseline_val = node.get("value")
        if attr == "charging_enabled":
            return {
                "key": key,
                "supply": supply,
                "attribute": attr,
                "path": node["path"],
                "pause_value": "0",
                "charge_value": "1",
                "baseline_value": baseline_val if baseline_val is not None else "1",
            }
        if attr == "input_suspend":
            return {
                "key": key,
                "supply": supply,
                "attribute": attr,
                "path": node["path"],
                "pause_value": "1",
                "charge_value": "0",
                "baseline_value": baseline_val if baseline_val is not None else "0",
            }
        if attr == "constant_charge_current_max":
            # Require a positive baseline current so charging can be safely resumed.
            # When sysfs currently reads "0" (e.g. after a crash or --once pause),
            # fall back to a validated positive saved baseline if available.
            if (
                baseline_val is None
                or not isinstance(baseline_val, str)
                or not baseline_val.isascii()
                or not baseline_val.isdigit()
            ):
                continue
            if int(baseline_val) > 0:
                effective_baseline = baseline_val
            elif int(baseline_val) == 0:
                parsed_saved = (
                    _parse_positive_int_str(saved_charge_current_baseline)
                    if isinstance(saved_charge_current_baseline, str)
                    else None
                )
                if parsed_saved is None:
                    continue
                effective_baseline = parsed_saved
            else:
                continue
            return {
                "key": key,
                "supply": supply,
                "attribute": attr,
                "path": node["path"],
                "pause_value": "0",
                "charge_value": effective_baseline,
                "baseline_value": effective_baseline,
            }
    return None


def _pmic_restore_spec(key: str) -> Optional[Tuple[str, str]]:
    """Return ``(pause_value, charge_value)`` for binary PMIC controls."""
    _, attr = key.split("/", 1)
    if attr == "charging_enabled":
        return ("0", "1")
    if attr == "input_suspend":
        return ("1", "0")
    return None


def _inspect_paused_pmic_nodes(
    sys_root: str,
    access_fn: Callable[[str, int], bool] = os.access,
    *,
    baseline_path: Optional[str] = None,
    saved_charge_current_baseline: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Classify existing PMIC controls into restorable paused nodes, zero-current nodes, and skipped nodes."""
    ps_info = probe_power_supplies(sys_root=sys_root, access_fn=access_fn)
    pmic_controls = ps_info.get("pmic_controls", {})
    paused_binary: List[Dict[str, Any]] = []
    zero_current: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []

    for key in PMIC_SELECTION_PRIORITY:
        node = pmic_controls.get(key)
        if not node or not node.get("exists"):
            continue
        raw_val = node.get("value")
        val = raw_val.strip() if isinstance(raw_val, str) else None
        spec = _pmic_restore_spec(key)
        if spec is not None:
            pause_value, charge_value = spec
            if val == pause_value:
                paused_binary.append(
                    {
                        "key": key,
                        "path": node["path"],
                        "current_value": val,
                        "pause_value": pause_value,
                        "charge_value": charge_value,
                        "write_eligible": bool(node.get("write_eligible")),
                        "verification_status": node.get("verification_status"),
                    }
                )
            else:
                skipped.append(
                    {
                        "key": key,
                        "path": node["path"],
                        "value": val,
                        "reason": "already_enabled" if val is not None else "unreadable",
                    }
                )
            continue

        _, attr = key.split("/", 1)
        if attr == "constant_charge_current_max":
            if val is not None and val.isascii() and val.isdigit() and int(val) == 0:
                effective_baseline: Optional[str] = None
                if isinstance(saved_charge_current_baseline, str):
                    effective_baseline = _parse_positive_int_str(
                        saved_charge_current_baseline
                    )
                elif baseline_path is not None:
                    effective_baseline = load_charge_current_baseline(
                        baseline_path,
                        expected_path=node["path"],
                        expected_key=key,
                    )
                if effective_baseline is not None:
                    paused_binary.append(
                        {
                            "key": key,
                            "path": node["path"],
                            "current_value": val,
                            "pause_value": "0",
                            "charge_value": effective_baseline,
                            "write_eligible": bool(node.get("write_eligible")),
                            "verification_status": node.get("verification_status"),
                        }
                    )
                else:
                    zero_current.append(
                        {
                            "key": key,
                            "path": node["path"],
                            "value": val,
                            "error": (
                                f"{key} reads 0 with no saved positive baseline; "
                                "refusing to invent a charge current limit"
                            ),
                        }
                    )
            else:
                skipped.append(
                    {
                        "key": key,
                        "path": node["path"],
                        "value": val,
                        "reason": "already_enabled" if val is not None else "unreadable",
                    }
                )

    return paused_binary, zero_current, skipped


def restore_paused_pmic_charging(
    *,
    sys_root: str = "/sys",
    out_dir: Optional[str] = None,
    lock_path: Optional[str] = None,
    baseline_path: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    access_fn: Callable[[str, int], bool] = os.access,
    write_fn: Callable[[str, str], Tuple[bool, Optional[str]]] = safe_write_text,
) -> Dict[str, Any]:
    """Restore paused PMIC charging controls under the non-blocking battery guard lock.

    Inspects ``PMIC_SELECTION_PRIORITY`` nodes via ``probe_power_supplies``:
      - Restores binary controls (``battery/charging_enabled``, ``battery/input_suspend``,
        ``usb/input_suspend``) holding ``pause_value`` back to ``charge_value``.
      - Restores ``battery/constant_charge_current_max`` reading ``0`` when a valid
        saved positive baseline snapshot exists, and clears the snapshot afterward.
      - Refuses to invent a limit when ``battery/constant_charge_current_max`` reads ``0``
        without a saved positive baseline.
      - Treats missing PMIC nodes or already-enabled controls as a safe no-op.
    """
    resolved_out_dir = (
        out_dir if out_dir is not None else str(lab_runtime_dir(MODULE_NAME, env=env))
    )
    resolved_lock_path = (
        lock_path
        if lock_path is not None
        else os.path.join(resolved_out_dir, DEFAULT_BATTERY_GUARD_LOCK_NAME)
    )
    resolved_baseline_path = resolve_battery_guard_baseline_path(
        baseline_path=baseline_path,
        out_dir=out_dir,
        lock_path=lock_path,
        env=env,
    )

    lock = SingleInstanceLock(resolved_lock_path)
    try:
        lock.acquire()
    except LockBusyError as exc:
        return {
            "ok": False,
            "status": STATUS_STANDBY,
            "reason": STANDBY_LOCK_CONTENTION,
            "error": str(exc),
            "sys_root": sys_root,
            "lock_path": resolved_lock_path,
            "restored": [],
            "skipped": [],
            "failed": [],
        }
    except OSError as exc:
        # On dev hosts or non-root environments where the default runtime dir
        # is unwritable, allow a read-only no-op when no PMIC node is paused.
        paused_binary, zero_current, skipped = _inspect_paused_pmic_nodes(
            sys_root=sys_root,
            access_fn=access_fn,
            baseline_path=resolved_baseline_path,
        )
        if not paused_binary and not zero_current:
            return {
                "ok": True,
                "status": STATUS_OK,
                "reason": "already_enabled" if skipped else "no_pmic_nodes",
                "error": None,
                "sys_root": sys_root,
                "lock_path": resolved_lock_path,
                "restored": [],
                "skipped": skipped,
                "failed": [],
            }
        return {
            "ok": False,
            "status": STATUS_STANDBY,
            "reason": STANDBY_WRITE_ERROR,
            "error": f"{type(exc).__name__}: {exc}",
            "sys_root": sys_root,
            "lock_path": resolved_lock_path,
            "restored": [],
            "skipped": skipped,
            "failed": [
                {
                    "key": item["key"],
                    "path": item["path"],
                    "error": item.get("error") or f"{type(exc).__name__}: {exc}",
                }
                for item in (paused_binary + zero_current)
            ],
        }

    try:
        paused_binary, zero_current, skipped = _inspect_paused_pmic_nodes(
            sys_root=sys_root,
            access_fn=access_fn,
            baseline_path=resolved_baseline_path,
        )
        restored: List[Dict[str, Any]] = []
        failed: List[Dict[str, Any]] = []

        for item in paused_binary:
            if not item["write_eligible"]:
                failed.append(
                    {
                        "key": item["key"],
                        "path": item["path"],
                        "value": item["charge_value"],
                        "error": (
                            f"PMIC control {item['key']} is not writable "
                            f"({item['verification_status']})"
                        ),
                    }
                )
                continue
            ok, err = write_fn(item["path"], item["charge_value"])
            if ok:
                restored.append(
                    {
                        "key": item["key"],
                        "path": item["path"],
                        "from_value": item["current_value"],
                        "value": item["charge_value"],
                    }
                )
                if item["key"] == _CONSTANT_CHARGE_CURRENT_KEY:
                    clear_charge_current_baseline(resolved_baseline_path)
            else:
                failed.append(
                    {
                        "key": item["key"],
                        "path": item["path"],
                        "value": item["charge_value"],
                        "error": err or f"failed to write {item['path']}",
                    }
                )

        for item in zero_current:
            failed.append(
                {
                    "key": item["key"],
                    "path": item["path"],
                    "value": item["value"],
                    "error": item["error"],
                }
            )

        if failed:
            err_summary = "; ".join(
                f"{entry['key']}: {entry['error']}" for entry in failed
            )
            return {
                "ok": False,
                "status": STATUS_STANDBY,
                "reason": STANDBY_WRITE_ERROR,
                "error": err_summary,
                "sys_root": sys_root,
                "lock_path": resolved_lock_path,
                "restored": restored,
                "skipped": skipped,
                "failed": failed,
            }

        if restored:
            reason = "restored"
        elif skipped:
            reason = "already_enabled"
        else:
            reason = "no_pmic_nodes"
        return {
            "ok": True,
            "status": STATUS_OK,
            "reason": reason,
            "error": None,
            "sys_root": sys_root,
            "lock_path": resolved_lock_path,
            "restored": restored,
            "skipped": skipped,
            "failed": [],
        }
    finally:
        lock.release()


def format_guard_state(
    state_token: str,
    capacity: Optional[int],
    ts: Optional[float] = None,
) -> str:
    """Format guard.state content compatible with ``deck/deck_server.py:L343``.

    ``deck_server.py:L343`` parses ``f.read().split()[0]`` as ``battery["guard"]``.
    """
    cap_str = str(capacity) if capacity is not None else "0"
    ts_int = int(time.time() if ts is None else ts)
    return f"{state_token} {cap_str} {ts_int}\n"


def write_guard_state(
    guard_state_path: str,
    state_token: str,
    capacity: Optional[int],
    ts: Optional[float] = None,
) -> Tuple[bool, Optional[str]]:
    """Atomically write guard.state, catching OSError/PermissionError cleanly."""
    try:
        atomic_write_text(
            guard_state_path,
            format_guard_state(state_token, capacity, ts=ts),
        )
        return True, None
    except (OSError, PermissionError) as exc:
        return False, f"{type(exc).__name__}: {exc}"


def evaluate_hysteresis(
    capacity_pct: int,
    current_mode: str,
    *,
    low_pct: int = DEFAULT_LOW_PCT,
    high_pct: int = DEFAULT_HIGH_PCT,
) -> str:
    """Return target charging mode ('paused' or 'charging') using 40%-80% hysteresis."""
    if (
        isinstance(capacity_pct, bool)
        or not isinstance(capacity_pct, int)
        or not (0 <= capacity_pct <= 100)
    ):
        raise ValueError(
            f"Invalid battery capacity_pct: {capacity_pct!r} (expected int in 0..100)"
        )
    if capacity_pct >= high_pct:
        return "paused"
    if capacity_pct <= low_pct:
        return "charging"
    return current_mode if current_mode in ("paused", "charging") else "charging"


class BatteryGuard:
    """Versioned opt-in battery-ceiling hysteresis controller."""

    def __init__(
        self,
        *,
        low_pct: int = DEFAULT_LOW_PCT,
        high_pct: int = DEFAULT_HIGH_PCT,
        interval_seconds: float = 30.0,
        sys_root: str = "/sys",
        proc_root: str = "/proc",
        out_dir: Optional[str] = None,
        lock_path: Optional[str] = None,
        baseline_path: Optional[str] = None,
        guard_state_path: str = DEFAULT_GUARD_STATE_PATH,
        log_path: Optional[str] = None,
        ready_file: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        access_fn: Callable[[str, int], bool] = os.access,
        write_fn: Callable[[str, str], Tuple[bool, Optional[str]]] = safe_write_text,
        install_signals: bool = True,
    ) -> None:
        if not (0 < low_pct < high_pct <= 100):
            raise ValueError(
                f"Invalid hysteresis thresholds: low_pct={low_pct}, high_pct={high_pct}"
            )
        validated_interval = validate_finite_seconds(
            interval_seconds, "interval_seconds"
        )
        resolved_out_dir = (
            out_dir if out_dir is not None else str(lab_runtime_dir(MODULE_NAME, env=env))
        )
        self.low_pct = int(low_pct)
        self.high_pct = int(high_pct)
        self.interval_seconds = max(0.05, validated_interval)
        self.sys_root = sys_root
        self.proc_root = proc_root
        self.out_dir = resolved_out_dir
        self.lock_path = (
            lock_path
            if lock_path is not None
            else os.path.join(resolved_out_dir, DEFAULT_BATTERY_GUARD_LOCK_NAME)
        )
        self.baseline_path = resolve_battery_guard_baseline_path(
            baseline_path=baseline_path,
            out_dir=out_dir,
            lock_path=lock_path,
            env=env,
        )
        self.guard_state_path = guard_state_path
        self.log_path = (
            log_path
            if log_path is not None
            else os.path.join(resolved_out_dir, "battery_guard.jsonl")
        )
        self.ready_file = ready_file
        self.env = env
        self.access_fn = access_fn
        self.write_fn = write_fn
        self.install_signals = install_signals

        self._stop_event = threading.Event()
        self._exit_reason = "completed"
        self._prev_sigint: Any = None
        self._prev_sigterm: Any = None
        self._prev_sighup: Any = None

    def _on_signal(self, signum: int, _frame: Any) -> None:
        name = signal.Signals(signum).name
        self._exit_reason = f"signal_{name}"
        self._stop_event.set()

    def _register_signals(self) -> None:
        if not self.install_signals:
            return
        if threading.current_thread() is not threading.main_thread():
            return
        self._prev_sigint = signal.getsignal(signal.SIGINT)
        self._prev_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGINT, self._on_signal)
        signal.signal(signal.SIGTERM, self._on_signal)
        if hasattr(signal, "SIGHUP"):
            prev_sighup = signal.getsignal(signal.SIGHUP)
            if prev_sighup != signal.SIG_IGN:
                self._prev_sighup = prev_sighup
                signal.signal(signal.SIGHUP, self._on_signal)

    def _unregister_signals(self) -> None:
        if not self.install_signals:
            return
        if threading.current_thread() is not threading.main_thread():
            return
        if self._prev_sigint is not None:
            signal.signal(signal.SIGINT, self._prev_sigint)
            self._prev_sigint = None
        if self._prev_sigterm is not None:
            signal.signal(signal.SIGTERM, self._prev_sigterm)
            self._prev_sigterm = None
        if hasattr(signal, "SIGHUP") and self._prev_sighup is not None:
            signal.signal(signal.SIGHUP, self._prev_sighup)
            self._prev_sighup = None

    def _infer_initial_mode(self, control: Mapping[str, Any]) -> str:
        cur = safe_read_text(control["path"])
        if cur is not None and cur == control["pause_value"]:
            return "paused"
        return "charging"

    def _write_ready_file(
        self,
        status: str,
        reason: Optional[str],
        mode: Optional[str] = None,
    ) -> None:
        if not self.ready_file:
            return
        payload: Dict[str, Any] = {
            "status": status,
            "reason": reason,
            "mode": mode,
            "pid": os.getpid(),
        }
        try:
            atomic_write_json(self.ready_file, payload)
        except (OSError, PermissionError):
            pass

    def run(
        self,
        *,
        once: bool = False,
        max_cycles: Optional[int] = None,
        duration_seconds: Optional[float] = None,
        restore_on_exit: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Run the battery guard loop (or single cycle when ``once=True``)."""
        validated_duration: Optional[float] = (
            validate_finite_seconds(duration_seconds, "duration_seconds")
            if duration_seconds is not None
            else None
        )
        now = utc_iso()
        if not is_opt_in_enabled(self.env):
            self._write_ready_file("standby", STANDBY_OPT_IN_DISABLED)
            return {
                "stage": "battery_guard",
                "status": STATUS_STANDBY,
                "reason": STANDBY_OPT_IN_DISABLED,
                "opt_in_env": ENV_OPT_IN,
                "utc": now,
            }

        sysfs_status = check_sysfs_available(
            sys_root=self.sys_root, proc_root=self.proc_root
        )
        if not sysfs_status["available"]:
            write_guard_state(self.guard_state_path, "standby", None)
            self._write_ready_file("standby", STANDBY_SYSFS_UNAVAILABLE, mode="standby")
            return {
                "stage": "battery_guard",
                "status": STATUS_STANDBY,
                "reason": STANDBY_SYSFS_UNAVAILABLE,
                "sysfs": sysfs_status,
                "utc": now,
            }

        lock = SingleInstanceLock(self.lock_path)
        try:
            lock.acquire()
        except LockBusyError as exc:
            self._write_ready_file("standby", STANDBY_LOCK_CONTENTION)
            return {
                "stage": "battery_guard",
                "status": STATUS_STANDBY,
                "reason": STANDBY_LOCK_CONTENTION,
                "error": str(exc),
                "utc": now,
            }
        except OSError as exc:
            write_guard_state(self.guard_state_path, "standby", None)
            self._write_ready_file("standby", STANDBY_WRITE_ERROR, mode="standby")
            return {
                "stage": "battery_guard",
                "status": STATUS_STANDBY,
                "reason": STANDBY_WRITE_ERROR,
                "error": f"{type(exc).__name__}: {exc}",
                "utc": now,
            }

        # Default: restore charging-enabled PMIC state on exit for continuous runs,
        # preserve the newly applied hysteresis state for --once invocations.
        should_restore = (not once) if restore_on_exit is None else restore_on_exit
        control: Optional[Dict[str, Any]] = None
        last_capacity: Optional[int] = None
        pmic_mutated = False
        pmic_restored = False
        ready_written = False
        cycles = 0

        def _restore_pmic_once() -> Optional[Dict[str, Any]]:
            nonlocal pmic_restored
            if not (
                should_restore
                and control is not None
                and pmic_mutated
                and not pmic_restored
            ):
                return None
            pmic_restored = True
            ok, err = self.write_fn(control["path"], control["charge_value"])
            if ok and control["attribute"] == "constant_charge_current_max":
                clear_charge_current_baseline(self.baseline_path)
            return {
                "ok": ok,
                "error": err,
                "path": control["path"],
                "value": control["charge_value"],
            }

        def _log_restore_failure(
            exit_reason: str,
            restored: Optional[Dict[str, Any]] = None,
            *,
            error: Optional[str] = None,
        ) -> None:
            record: Dict[str, Any] = {
                "event": "pmic_restore_error",
                "exit_reason": exit_reason,
                "pmic_control": control["key"] if control is not None else None,
                "path": (
                    restored.get("path")
                    if restored is not None
                    else (control["path"] if control is not None else None)
                ),
                "value": (
                    restored.get("value")
                    if restored is not None
                    else (control["charge_value"] if control is not None else None)
                ),
                "error": (
                    error
                    if error is not None
                    else (restored.get("error") if restored is not None else None)
                ),
                "capacity_pct": last_capacity,
                "utc": utc_iso(),
            }
            try:
                append_jsonl(self.log_path, record)
            except Exception:
                pass

        try:
            self._register_signals()
            power_supply = probe_power_supplies(
                sys_root=self.sys_root,
                access_fn=self.access_fn,
                sysfs_available=True,
            )
            saved_baseline: Optional[str] = None
            cc_node = power_supply.get("pmic_controls", {}).get(
                _CONSTANT_CHARGE_CURRENT_KEY
            )
            if cc_node and isinstance(cc_node.get("path"), str):
                saved_baseline = load_charge_current_baseline(
                    self.baseline_path,
                    expected_path=cc_node["path"],
                    expected_key=_CONSTANT_CHARGE_CURRENT_KEY,
                )
            control = select_writable_pmic_control(
                {"power_supply": power_supply},
                saved_charge_current_baseline=saved_baseline,
            )
            if control is None:
                pmic_diag = power_supply.get("pmic_controls", {})
                write_guard_state(self.guard_state_path, "standby", None)
                ready_written = True
                self._write_ready_file("standby", STANDBY_NO_WRITABLE_PMIC, mode="standby")
                return {
                    "stage": "battery_guard",
                    "status": STATUS_STANDBY,
                    "reason": STANDBY_NO_WRITABLE_PMIC,
                    "utc": utc_iso(),
                    "checked_pmic_controls": {
                        k: {
                            "exists": v.get("exists"),
                            "mode_octal": v.get("mode_octal"),
                            "verification_status": v.get("verification_status"),
                        }
                        for k, v in pmic_diag.items()
                    },
                    "message": (
                        "No writable PMIC charging control found "
                        "(checked charging_enabled, input_suspend, "
                        "constant_charge_current_max); entering STANDBY."
                    ),
                }

            current_mode = self._infer_initial_mode(control)
            cycles = 0
            transitions: List[Dict[str, Any]] = []
            deadline = (
                time.monotonic() + validated_duration
                if validated_duration is not None
                else None
            )

            while not self._stop_event.is_set():
                bat = read_battery_telemetry(sys_root=self.sys_root)
                cap = bat["capacity_pct"]
                if (
                    cap is None
                    or isinstance(cap, bool)
                    or not isinstance(cap, int)
                    or not (0 <= cap <= 100)
                ):
                    restored_pmic = _restore_pmic_once()
                    if restored_pmic is not None and not restored_pmic["ok"]:
                        _log_restore_failure(STANDBY_UNREADABLE_TELEMETRY, restored_pmic)
                    write_guard_state(self.guard_state_path, "standby", None)
                    if not ready_written:
                        ready_written = True
                        self._write_ready_file(
                            "standby", STANDBY_UNREADABLE_TELEMETRY, mode="standby"
                        )
                    raw_cap = bat.get("capacity")
                    if raw_cap is not None:
                        message = (
                            f"Battery capacity is unreadable or out of 0-100 range "
                            f"(raw={raw_cap!r}); entering STANDBY."
                        )
                    elif cap is not None:
                        message = (
                            f"Battery capacity is unreadable or out of 0-100 range "
                            f"(capacity_pct={cap!r}); entering STANDBY."
                        )
                    else:
                        message = "Battery capacity is missing or unreadable; entering STANDBY."
                    payload: Dict[str, Any] = {
                        "stage": "battery_guard",
                        "status": STATUS_STANDBY,
                        "reason": STANDBY_UNREADABLE_TELEMETRY,
                        "utc": utc_iso(),
                        "pmic_control": control["key"],
                        "cycles": cycles,
                        "restored_pmic": restored_pmic,
                        "message": message,
                    }
                    if raw_cap is not None:
                        payload["raw_capacity"] = raw_cap
                    return payload

                last_capacity = cap
                target_mode = evaluate_hysteresis(
                    cap,
                    current_mode,
                    low_pct=self.low_pct,
                    high_pct=self.high_pct,
                )
                target_val = (
                    control["pause_value"]
                    if target_mode == "paused"
                    else control["charge_value"]
                )

                # Write PMIC node on first cycle or mode transition
                if cycles == 0 or target_mode != current_mode:
                    if (
                        control["attribute"] == "constant_charge_current_max"
                        and target_val == control["pause_value"]
                    ):
                        try:
                            save_charge_current_baseline(
                                self.baseline_path,
                                key=control["key"],
                                path=control["path"],
                                baseline_value=control["baseline_value"],
                            )
                        except (OSError, PermissionError, ValueError) as exc:
                            restored_pmic = _restore_pmic_once()
                            if restored_pmic is not None and not restored_pmic["ok"]:
                                _log_restore_failure(
                                    STANDBY_WRITE_ERROR, restored_pmic
                                )
                            write_guard_state(self.guard_state_path, "standby", cap)
                            if not ready_written:
                                ready_written = True
                                self._write_ready_file(
                                    "standby", STANDBY_WRITE_ERROR, mode="standby"
                                )
                            return {
                                "stage": "battery_guard",
                                "status": STATUS_STANDBY,
                                "reason": STANDBY_WRITE_ERROR,
                                "utc": utc_iso(),
                                "pmic_control": control["key"],
                                "error": (
                                    f"Failed to persist charge current baseline: "
                                    f"{type(exc).__name__}: {exc}"
                                ),
                                "cycles": cycles,
                                "restored_pmic": restored_pmic,
                            }
                    ok, err = self.write_fn(control["path"], target_val)
                    if not ok:
                        restored_pmic = _restore_pmic_once()
                        if restored_pmic is not None and not restored_pmic["ok"]:
                            _log_restore_failure(STANDBY_WRITE_ERROR, restored_pmic)
                        write_guard_state(self.guard_state_path, "standby", cap)
                        if not ready_written:
                            ready_written = True
                            self._write_ready_file(
                                "standby", STANDBY_WRITE_ERROR, mode="standby"
                            )
                        return {
                            "stage": "battery_guard",
                            "status": STATUS_STANDBY,
                            "reason": STANDBY_WRITE_ERROR,
                            "utc": utc_iso(),
                            "pmic_control": control["key"],
                            "error": err,
                            "cycles": cycles,
                            "restored_pmic": restored_pmic,
                        }
                    pmic_mutated = True
                    if (
                        control["attribute"] == "constant_charge_current_max"
                        and target_val == control["charge_value"]
                    ):
                        clear_charge_current_baseline(self.baseline_path)
                    if cycles > 0 or target_mode != current_mode:
                        transitions.append(
                            {
                                "utc": utc_iso(),
                                "capacity_pct": cap,
                                "from_mode": current_mode,
                                "to_mode": target_mode,
                                "written_value": target_val,
                            }
                        )
                    current_mode = target_mode

                state_ok, state_err = write_guard_state(
                    self.guard_state_path, current_mode, cap
                )
                if not ready_written:
                    ready_written = True
                    self._write_ready_file("ok", None, mode=current_mode)
                try:
                    append_jsonl(
                        self.log_path,
                        {
                            "event": "guard_tick",
                            "cycle": cycles,
                            "mode": current_mode,
                            "capacity_pct": cap,
                            "mW": bat["mW"],
                            "pmic_control": control["key"],
                            "guard_state_written": state_ok,
                            "guard_state_error": state_err,
                            "utc": utc_iso(),
                        },
                    )
                except OSError:
                    pass

                cycles += 1
                if once:
                    break
                if max_cycles is not None and cycles >= max_cycles:
                    break
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._stop_event.wait(timeout=min(self.interval_seconds, remaining))
                else:
                    self._stop_event.wait(timeout=self.interval_seconds)

            restored_pmic = _restore_pmic_once()
            if restored_pmic is not None and not restored_pmic["ok"]:
                write_guard_state(self.guard_state_path, "standby", last_capacity)
                _log_restore_failure(self._exit_reason, restored_pmic)
                return {
                    "stage": "battery_guard",
                    "status": STATUS_STANDBY,
                    "reason": STANDBY_WRITE_ERROR,
                    "exit_reason": self._exit_reason,
                    "utc": utc_iso(),
                    "pmic_control": control,
                    "low_pct": self.low_pct,
                    "high_pct": self.high_pct,
                    "final_mode": current_mode,
                    "last_capacity_pct": last_capacity,
                    "cycles": cycles,
                    "transitions": transitions,
                    "guard_state_path": self.guard_state_path,
                    "error": restored_pmic["error"],
                    "restored_pmic": restored_pmic,
                }
            if (not once and cycles > 0) or (
                restored_pmic is not None and restored_pmic["ok"]
            ):
                cap_for_state = last_capacity
                if cap_for_state is None:
                    try:
                        cap_for_state = read_battery_telemetry(
                            sys_root=self.sys_root
                        )["capacity_pct"]
                    except Exception:
                        cap_for_state = None
                write_guard_state(self.guard_state_path, "off", cap_for_state)
            elif self._stop_event.is_set() and cycles == 0:
                cap_for_state = last_capacity
                if cap_for_state is None:
                    try:
                        cap_for_state = read_battery_telemetry(
                            sys_root=self.sys_root
                        )["capacity_pct"]
                    except Exception:
                        cap_for_state = None
                write_guard_state(self.guard_state_path, "standby", cap_for_state)

            return {
                "stage": "battery_guard",
                "status": STATUS_OK,
                "reason": self._exit_reason,
                "utc": utc_iso(),
                "pmic_control": control,
                "low_pct": self.low_pct,
                "high_pct": self.high_pct,
                "final_mode": current_mode,
                "last_capacity_pct": last_capacity,
                "cycles": cycles,
                "transitions": transitions,
                "guard_state_path": self.guard_state_path,
                "restored_pmic": restored_pmic,
            }
        finally:
            if not ready_written and not (self._stop_event.is_set() and cycles == 0):
                ready_written = True
                fallback_reason = (
                    self._exit_reason
                    if self._stop_event.is_set()
                    else STANDBY_WRITE_ERROR
                )
                self._write_ready_file("standby", fallback_reason, mode="standby")
            if (
                should_restore
                and control is not None
                and pmic_mutated
                and not pmic_restored
            ):
                try:
                    fallback_restored = _restore_pmic_once()
                    if fallback_restored is not None:
                        if fallback_restored["ok"]:
                            try:
                                write_guard_state(
                                    self.guard_state_path, "off", last_capacity
                                )
                            except Exception:
                                pass
                        else:
                            try:
                                write_guard_state(
                                    self.guard_state_path, "standby", last_capacity
                                )
                            except Exception:
                                pass
                            _log_restore_failure(
                                "unexpected_exception", fallback_restored
                            )
                except Exception as exc:
                    try:
                        write_guard_state(
                            self.guard_state_path, "standby", last_capacity
                        )
                    except Exception:
                        pass
                    _log_restore_failure(
                        "unexpected_exception",
                        error=f"{type(exc).__name__}: {exc}",
                    )
            self._unregister_signals()
            lock.release()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Versioned opt-in battery-ceiling guard (40%-80% hysteresis) "
            "(requires DECK_LAB_POWER_PROFILE=1)."
        )
    )
    parser.add_argument(
        "--low-pct",
        type=int,
        default=DEFAULT_LOW_PCT,
        help=f"Resume charging at or below this SoC %% (default: {DEFAULT_LOW_PCT}).",
    )
    parser.add_argument(
        "--high-pct",
        type=int,
        default=DEFAULT_HIGH_PCT,
        help=f"Pause charging at or above this SoC %% (default: {DEFAULT_HIGH_PCT}).",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=30.0,
        help="Polling interval in seconds (default: 30.0).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Evaluate hysteresis once, apply, update guard.state, and exit.",
    )
    parser.add_argument(
        "--max-cycles",
        type=int,
        default=None,
        help="Optional maximum number of polling cycles.",
    )
    parser.add_argument(
        "--duration-seconds",
        type=float,
        default=None,
        help="Optional run duration in seconds.",
    )
    parser.add_argument("--sys-root", default="/sys", help="Sysfs root path.")
    parser.add_argument("--proc-root", default="/proc", help="Procfs root path.")
    default_out_dir = str(lab_runtime_dir(MODULE_NAME))
    default_lock_path = os.path.join(default_out_dir, DEFAULT_BATTERY_GUARD_LOCK_NAME)
    default_baseline_path = os.path.join(
        default_out_dir, DEFAULT_BATTERY_GUARD_BASELINE_NAME
    )
    default_log_path = os.path.join(default_out_dir, "battery_guard.jsonl")
    parser.add_argument(
        "--out-dir",
        default=None,
        help=f"Output directory for lockfile and logs (default: {default_out_dir}).",
    )
    parser.add_argument(
        "--lock-path",
        default=None,
        help=f"Single-writer flock path (default: {default_lock_path}).",
    )
    parser.add_argument(
        "--baseline-path",
        default=None,
        help=(
            f"Path to charge-current baseline snapshot "
            f"(default: {default_baseline_path})."
        ),
    )
    parser.add_argument(
        "--guard-state-path",
        default=DEFAULT_GUARD_STATE_PATH,
        help=f"Path to guard.state (default: {DEFAULT_GUARD_STATE_PATH}).",
    )
    parser.add_argument(
        "--log-path",
        default=None,
        help=f"JSONL log path (default: {default_log_path}).",
    )
    parser.add_argument(
        "--ready-file",
        default=None,
        help="Optional path to atomically write JSON startup readiness status.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        validate_finite_seconds(args.interval, "--interval")
        if args.duration_seconds is not None:
            validate_finite_seconds(args.duration_seconds, "--duration-seconds")
        guard = BatteryGuard(
            low_pct=args.low_pct,
            high_pct=args.high_pct,
            interval_seconds=args.interval,
            sys_root=args.sys_root,
            proc_root=args.proc_root,
            out_dir=args.out_dir,
            lock_path=args.lock_path,
            baseline_path=args.baseline_path,
            guard_state_path=args.guard_state_path,
            log_path=args.log_path,
            ready_file=args.ready_file,
        )
        result = guard.run(
            once=args.once,
            max_cycles=args.max_cycles,
            duration_seconds=args.duration_seconds,
        )
    except ValueError as exc:
        print(
            json.dumps(
                {
                    "stage": "battery_guard",
                    "status": STATUS_STANDBY,
                    "reason": "invalid_timing_argument",
                    "message": str(exc),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
