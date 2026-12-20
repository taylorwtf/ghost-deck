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

PMIC_BASELINE_FILENAME = "pmic_baseline.json"


def _is_positive_int_str(value: Any) -> bool:
    return (
        isinstance(value, str)
        and value.isascii()
        and value.isdigit()
        and int(value) > 0
    )


def load_pmic_baseline(path: str) -> Optional[Dict[str, str]]:
    """Load and validate a persisted PMIC baseline sidecar JSON file."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    node_path = payload.get("path")
    baseline_value = payload.get("baseline_value")
    if (
        not isinstance(node_path, str)
        or not node_path.strip()
        or not isinstance(baseline_value, str)
        or not baseline_value.strip()
    ):
        return None
    result: Dict[str, str] = {
        "path": node_path,
        "baseline_value": baseline_value.strip(),
    }
    key = payload.get("key")
    if isinstance(key, str) and key:
        result["key"] = key
    return result


def save_pmic_baseline(
    path: str, control: Mapping[str, Any]
) -> Tuple[bool, Optional[str]]:
    """Atomically persist the original PMIC control path and baseline value."""
    payload = {
        "key": str(control["key"]),
        "path": str(control["path"]),
        "baseline_value": str(control["baseline_value"]),
        "utc": utc_iso(),
    }
    try:
        atomic_write_json(path, payload)
        return True, None
    except (OSError, PermissionError) as exc:
        return False, f"{type(exc).__name__}: {exc}"


def clear_pmic_baseline(path: str) -> None:
    """Remove the PMIC baseline sidecar file if present."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError:
        pass


def select_writable_pmic_control(
    manifest: Mapping[str, Any],
    baseline_record: Optional[Mapping[str, Any]] = None,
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
            # When the live node reads "0" (e.g. paused by a prior --once run),
            # accept it only if the sidecar holds a valid positive baseline for
            # this exact control node path.
            effective_baseline = baseline_val
            if effective_baseline == "0" and isinstance(baseline_record, Mapping):
                saved_path = baseline_record.get("path")
                saved_val = baseline_record.get("baseline_value")
                if (
                    isinstance(saved_path, str)
                    and os.path.normpath(saved_path) == os.path.normpath(node["path"])
                    and _is_positive_int_str(saved_val)
                ):
                    effective_baseline = str(saved_val)
            if not _is_positive_int_str(effective_baseline):
                continue
            return {
                "key": key,
                "supply": supply,
                "attribute": attr,
                "path": node["path"],
                "pause_value": "0",
                "charge_value": str(effective_baseline),
                "baseline_value": str(effective_baseline),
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
        if baseline_path is not None:
            self.baseline_path = baseline_path
        else:
            runtime_dir = os.path.dirname(os.path.abspath(log_path))
            self.baseline_path = os.path.join(runtime_dir, PMIC_BASELINE_FILENAME)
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
        restored = False
        standby_state_written = False

        def restore_pmic(*, update_guard_state: bool = True) -> Dict[str, Any]:
            assert control is not None
            ok, err = self.write_fn(control["path"], control["baseline_value"])
            result_info = {
                "ok": ok,
                "error": err,
                "path": control["path"],
                "value": control["baseline_value"],
            }
            if ok:
                clear_pmic_baseline(self.baseline_path)
                if update_guard_state:
                    write_guard_state(self.guard_state_path, "off", last_capacity)
            else:
                try:
                    append_jsonl(
                        self.log_path,
                        {
                            "event": "pmic_restore_error",
                            "pmic_control": control["key"],
                            "path": control["path"],
                            "value": control["baseline_value"],
                            "error": err,
                            "utc": utc_iso(),
                        },
                    )
                except OSError:
                    pass
            return result_info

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

            baseline_record = load_pmic_baseline(self.baseline_path)
            control = select_writable_pmic_control(
                manifest, baseline_record=baseline_record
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
                    standby_state_written = True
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
                    sidecar_written_now = False
                    if (
                        control["attribute"] == "constant_charge_current_max"
                        and target_mode == "paused"
                    ):
                        saved_ok, saved_err = save_pmic_baseline(
                            self.baseline_path, control
                        )
                        if not saved_ok:
                            write_guard_state(self.guard_state_path, "standby", cap)
                            standby_state_written = True
                            return {
                                "stage": "battery_guard",
                                "status": STATUS_STANDBY,
                                "reason": STANDBY_WRITE_ERROR,
                                "utc": utc_iso(),
                                "pmic_control": control["key"],
                                "error": saved_err,
                                "cycles": cycles,
                            }
                        sidecar_written_now = True

                    ok, err = self.write_fn(control["path"], target_val)
                    if not ok:
                        if sidecar_written_now and not pmic_mutated and current_mode != "paused":
                            clear_pmic_baseline(self.baseline_path)
                        write_guard_state(self.guard_state_path, "standby", cap)
                        standby_state_written = True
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
                    if target_mode == "charging":
                        clear_pmic_baseline(self.baseline_path)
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
            if should_restore and control is not None and pmic_mutated and not restored:
                restored_pmic = restore_pmic(update_guard_state=True)
                restored = True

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
                and not restored
            ):
                try:
                    restore_pmic(update_guard_state=not standby_state_written)
                except Exception as exc:
                    try:
                        append_jsonl(
                            self.log_path,
                            {
                                "event": "pmic_restore_error",
                                "pmic_control": control["key"],
                                "path": control["path"],
                                "value": control["baseline_value"],
                                "error": f"{type(exc).__name__}: {exc}",
                                "utc": utc_iso(),
                            },
                        )
                    except OSError:
                        pass
                restored = True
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
            "Optional JSON sidecar path for persisting PMIC baseline current "
            f"(default: <log-dir>/{PMIC_BASELINE_FILENAME})."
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
