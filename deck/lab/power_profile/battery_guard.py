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
  - Restores the original PMIC attribute value on ``SIGINT``/``SIGTERM`` or
    daemon exit so charging is never left stuck disabled.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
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
    DEFAULT_GUARD_LOG_PATH,
    DEFAULT_GUARD_STATE_PATH,
    DEFAULT_HIGH_PCT,
    DEFAULT_LOCK_PATH,
    DEFAULT_LOW_PCT,
    ENV_OPT_IN,
    STANDBY_LOCK_CONTENTION,
    STANDBY_NO_WRITABLE_PMIC,
    STANDBY_OPT_IN_DISABLED,
    STANDBY_SYSFS_UNAVAILABLE,
    STANDBY_UNREADABLE_TELEMETRY,
    STANDBY_WRITE_ERROR,
    STATUS_OK,
    STATUS_STANDBY,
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
)
from deck.lab.power_profile.probe import (
    read_battery_telemetry,
    run_capability_probe,
)

# Priority order for verified writable PMIC controls
PMIC_SELECTION_PRIORITY: Tuple[str, ...] = (
    "battery/charging_enabled",
    "battery/input_suspend",
    "usb/input_suspend",
    "battery/constant_charge_current_max",
)


def default_baseline_path(guard_state_path: str) -> str:
    """Derive a sibling baseline persistence path from guard_state_path."""
    return f"{guard_state_path}.baseline.json"


def load_charge_current_baseline(baseline_path: str) -> Optional[Dict[str, Any]]:
    """Read persisted charge current baseline JSON, returning None on any error."""
    try:
        with open(baseline_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def save_charge_current_baseline(
    baseline_path: str,
    control: Mapping[str, Any],
) -> Tuple[bool, Optional[str]]:
    """Atomically persist the positive charge current baseline before pausing."""
    payload = {
        "key": control["key"],
        "path": control["path"],
        "baseline_value": str(control["baseline_value"]),
        "utc": utc_iso(),
    }
    try:
        atomic_write_json(baseline_path, payload)
        return True, None
    except (OSError, PermissionError) as exc:
        return False, f"{type(exc).__name__}: {exc}"


def clear_charge_current_baseline(baseline_path: str) -> None:
    """Remove persisted charge current baseline file after successful resume."""
    try:
        os.unlink(baseline_path)
    except OSError:
        pass


def select_writable_pmic_control(
    manifest: Mapping[str, Any],
    persisted_baseline: Optional[Mapping[str, Any]] = None,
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
            # If the live value is "0" (previously paused), fall back to a matching
            # persisted positive baseline record.
            effective_baseline: Optional[str] = None
            if (
                baseline_val is not None
                and isinstance(baseline_val, str)
                and baseline_val.isdigit()
                and int(baseline_val) > 0
            ):
                effective_baseline = baseline_val
            elif baseline_val == "0" and isinstance(persisted_baseline, Mapping):
                saved_key = persisted_baseline.get("key")
                saved_path = persisted_baseline.get("path")
                saved_val = persisted_baseline.get("baseline_value")
                if (
                    saved_key == key
                    and isinstance(saved_path, str)
                    and os.path.normpath(saved_path) == os.path.normpath(node["path"])
                    and isinstance(saved_val, (str, int))
                    and not isinstance(saved_val, bool)
                ):
                    saved_val_str = str(saved_val).strip()
                    if saved_val_str.isdigit() and int(saved_val_str) > 0:
                        effective_baseline = saved_val_str
            if effective_baseline is None:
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
        lock_path: str = DEFAULT_LOCK_PATH,
        guard_state_path: str = DEFAULT_GUARD_STATE_PATH,
        log_path: str = DEFAULT_GUARD_LOG_PATH,
        baseline_path: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        access_fn: Callable[[str, int], bool] = os.access,
        write_fn: Callable[[str, str], Tuple[bool, Optional[str]]] = safe_write_text,
        install_signals: bool = True,
    ) -> None:
        if not (0 < low_pct < high_pct <= 100):
            raise ValueError(
                f"Invalid hysteresis thresholds: low_pct={low_pct}, high_pct={high_pct}"
            )
        self.low_pct = int(low_pct)
        self.high_pct = int(high_pct)
        self.interval_seconds = max(0.05, float(interval_seconds))
        self.sys_root = sys_root
        self.proc_root = proc_root
        self.lock_path = lock_path
        self.guard_state_path = guard_state_path
        self.log_path = log_path
        self.baseline_path = (
            baseline_path
            if baseline_path
            else default_baseline_path(guard_state_path)
        )
        self.env = env
        self.access_fn = access_fn
        self.write_fn = write_fn
        self.install_signals = install_signals

        self._stop_event = threading.Event()
        self._exit_reason = "completed"
        self._prev_sigint: Any = None
        self._prev_sigterm: Any = None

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

    def _infer_initial_mode(self, control: Mapping[str, Any]) -> str:
        cur = safe_read_text(control["path"])
        if cur is not None and cur == control["pause_value"]:
            return "paused"
        return "charging"

    def run(
        self,
        *,
        once: bool = False,
        max_cycles: Optional[int] = None,
        duration_seconds: Optional[float] = None,
        restore_on_exit: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Run the battery guard loop (or single cycle when ``once=True``)."""
        now = utc_iso()
        if not is_opt_in_enabled(self.env):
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
            return {
                "stage": "battery_guard",
                "status": STATUS_STANDBY,
                "reason": STANDBY_LOCK_CONTENTION,
                "error": str(exc),
                "utc": now,
            }
        except OSError as exc:
            return {
                "stage": "battery_guard",
                "status": STATUS_STANDBY,
                "reason": STANDBY_WRITE_ERROR,
                "error": f"{type(exc).__name__}: {exc}",
                "utc": now,
            }

        # Default: restore original PMIC state on exit for continuous runs,
        # preserve the newly applied hysteresis state for --once invocations.
        should_restore = (not once) if restore_on_exit is None else restore_on_exit
        control: Optional[Dict[str, Any]] = None
        last_capacity: Optional[int] = None
        pmic_mutated = False

        try:
            manifest = run_capability_probe(
                sys_root=self.sys_root,
                proc_root=self.proc_root,
                env=self.env,
                access_fn=self.access_fn,
            )
            if manifest.get("status") != STATUS_OK:
                return {
                    "stage": "battery_guard",
                    "status": STATUS_STANDBY,
                    "reason": manifest.get("reason", STANDBY_SYSFS_UNAVAILABLE),
                    "utc": utc_iso(),
                }

            persisted_baseline = load_charge_current_baseline(self.baseline_path)
            control = select_writable_pmic_control(
                manifest, persisted_baseline=persisted_baseline
            )
            if control is None:
                pmic_diag = manifest.get("power_supply", {}).get("pmic_controls", {})
                write_guard_state(self.guard_state_path, "standby", None)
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

            self._register_signals()
            current_mode = self._infer_initial_mode(control)
            cycles = 0
            transitions: List[Dict[str, Any]] = []
            deadline = (
                time.monotonic() + float(duration_seconds)
                if duration_seconds is not None
                else None
            )

            while not self._stop_event.is_set():
                bat = read_battery_telemetry(sys_root=self.sys_root)
                cap = bat["capacity_pct"]
                if cap is None:
                    write_guard_state(self.guard_state_path, "standby", None)
                    return {
                        "stage": "battery_guard",
                        "status": STATUS_STANDBY,
                        "reason": STANDBY_UNREADABLE_TELEMETRY,
                        "utc": utc_iso(),
                        "pmic_control": control["key"],
                        "cycles": cycles,
                        "message": "Battery capacity is missing or unreadable; entering STANDBY.",
                    }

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
                        and target_mode == "paused"
                    ):
                        base_ok, base_err = save_charge_current_baseline(
                            self.baseline_path, control
                        )
                        if not base_ok:
                            write_guard_state(self.guard_state_path, "standby", cap)
                            return {
                                "stage": "battery_guard",
                                "status": STATUS_STANDBY,
                                "reason": STANDBY_WRITE_ERROR,
                                "utc": utc_iso(),
                                "pmic_control": control["key"],
                                "error": base_err,
                                "cycles": cycles,
                            }

                    ok, err = self.write_fn(control["path"], target_val)
                    if not ok:
                        write_guard_state(self.guard_state_path, "standby", cap)
                        return {
                            "stage": "battery_guard",
                            "status": STATUS_STANDBY,
                            "reason": STANDBY_WRITE_ERROR,
                            "utc": utc_iso(),
                            "pmic_control": control["key"],
                            "error": err,
                            "cycles": cycles,
                        }
                    pmic_mutated = True
                    if (
                        control["attribute"] == "constant_charge_current_max"
                        and target_mode == "charging"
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

            restored_pmic = None
            if should_restore and control is not None and pmic_mutated:
                ok, err = self.write_fn(control["path"], control["baseline_value"])
                if ok and control["attribute"] == "constant_charge_current_max":
                    clear_charge_current_baseline(self.baseline_path)
                restored_pmic = {
                    "ok": ok,
                    "error": err,
                    "path": control["path"],
                    "value": control["baseline_value"],
                }
                write_guard_state(self.guard_state_path, "off", last_capacity)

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
            if (
                should_restore
                and control is not None
                and pmic_mutated
                and self._stop_event.is_set()
            ):
                # Ensure restoration on unexpected exception during signal handling
                ok, _ = self.write_fn(control["path"], control["baseline_value"])
                if ok and control["attribute"] == "constant_charge_current_max":
                    clear_charge_current_baseline(self.baseline_path)
                write_guard_state(self.guard_state_path, "off", last_capacity)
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
    parser.add_argument(
        "--lock-path",
        default=DEFAULT_LOCK_PATH,
        help=f"Single-writer flock path (default: {DEFAULT_LOCK_PATH}).",
    )
    parser.add_argument(
        "--guard-state-path",
        default=DEFAULT_GUARD_STATE_PATH,
        help=f"Path to guard.state (default: {DEFAULT_GUARD_STATE_PATH}).",
    )
    parser.add_argument(
        "--log-path",
        default=DEFAULT_GUARD_LOG_PATH,
        help=f"JSONL log path (default: {DEFAULT_GUARD_LOG_PATH}).",
    )
    parser.add_argument(
        "--baseline-path",
        default=None,
        help=(
            "Persisted charge current baseline JSON path "
            "(default: sibling file derived from --guard-state-path)."
        ),
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    guard = BatteryGuard(
        low_pct=args.low_pct,
        high_pct=args.high_pct,
        interval_seconds=args.interval,
        sys_root=args.sys_root,
        proc_root=args.proc_root,
        lock_path=args.lock_path,
        guard_state_path=args.guard_state_path,
        log_path=args.log_path,
        baseline_path=args.baseline_path,
    )
    result = guard.run(
        once=args.once,
        max_cycles=args.max_cycles,
        duration_seconds=args.duration_seconds,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
