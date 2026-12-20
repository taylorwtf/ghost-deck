#!/usr/bin/env python3
"""Stage 2 opt-in power profile switcher with baseline snapshot, deadman timer, and signal traps.

Supports ``recon_low_heat``, ``balanced``, and ``burst`` profiles across probed
writable ``cpufreq`` and ``devfreq`` sysfs controls.

Safety guarantees:
  - Requires ``DECK_LAB_POWER_PROFILE=1`` (else exits cleanly with ``STANDBY``).
  - Detects missing/unmounted ``/sys`` (else exits cleanly with ``STANDBY``).
  - Acquires a non-blocking ``flock`` lockfile before any sysfs write.
  - Snapshots all writable ``cpufreq`` and ``devfreq`` settings to JSON before
    mutating any kernel attribute.
  - Enforces a mandatory deadman timer plus ``SIGINT``, ``SIGTERM``, ``atexit``,
    and ``finally`` restoration so baseline governors and frequency limits
    always restore automatically.
"""

from __future__ import annotations

import argparse
import atexit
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
    DEFAULT_CRITICAL_TEMP_C,
    DEFAULT_DEADMAN_SECONDS,
    DEFAULT_LOCK_PATH,
    DEFAULT_MAX_TEMP_C,
    DEFAULT_PROFILE_LOG_PATH,
    DEFAULT_SNAPSHOT_PATH,
    ENV_OPT_IN,
    PROFILES,
    STANDBY_LOCK_CONTENTION,
    STANDBY_NO_WRITABLE_CONTROLS,
    STANDBY_OPT_IN_DISABLED,
    STANDBY_SYSFS_UNAVAILABLE,
    STANDBY_WRITE_ERROR,
    STATUS_OK,
    STATUS_STANDBY,
    THERMAL_STEPDOWN_HYSTERESIS,
)
from deck.lab.power_profile.io_utils import (
    LockBusyError,
    SingleInstanceLock,
    append_jsonl,
    atomic_write_json,
    check_sysfs_available,
    is_opt_in_enabled,
    safe_write_text,
    utc_iso,
)
from deck.lab.power_profile.probe import (
    run_capability_probe,
    sample_telemetry,
)

# Profile preference tables (first available governor in kernel list wins)
PROFILE_SPECS: Dict[str, Dict[str, Any]] = {
    "recon_low_heat": {
        "cpu_governors": ("powersave", "conservative", "interactive"),
        "cpu_max_freq_ratio": 0.5,  # pick lower-half frequency when available_frequencies exists
        "devfreq_governors": ("powersave", "simple_ondemand", "msm-adreno-tz"),
        "devfreq_max_freq_ratio": 0.5,
    },
    "balanced": {
        "cpu_governors": ("interactive", "ondemand", "schedutil", "powersave"),
        "cpu_max_freq_ratio": 1.0,
        "devfreq_governors": ("msm-adreno-tz", "simple_ondemand", "bw_hwmon", "cpufreq"),
        "devfreq_max_freq_ratio": 1.0,
    },
    "burst": {
        "cpu_governors": ("performance", "interactive"),
        "cpu_max_freq_ratio": 1.0,
        "devfreq_governors": ("performance", "msm-adreno-tz", "simple_ondemand"),
        "devfreq_max_freq_ratio": 1.0,
    },
}


THERMAL_STEPDOWN_NEXT: Dict[str, Optional[str]] = {
    "burst": "balanced",
    "balanced": "recon_low_heat",
    "recon_low_heat": None,
}


def _parse_int(raw: Optional[str]) -> Optional[int]:
    if raw is None:
        return None
    try:
        return int(raw.strip())
    except ValueError:
        return None


def _parse_tokens(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    return [tok for tok in raw.split() if tok]


def _parse_sorted_ints(raw: Optional[str]) -> List[int]:
    vals: List[int] = []
    for tok in _parse_tokens(raw):
        try:
            vals.append(int(tok))
        except ValueError:
            continue
    return sorted(set(vals))


def _choose_governor(
    preferences: Sequence[str], available_raw: Optional[str]
) -> Optional[str]:
    available = _parse_tokens(available_raw)
    if available:
        for pref in preferences:
            if pref in available:
                return pref
        return None
    # If available_governors is absent/unreadable, use primary preference
    return preferences[0] if preferences else None


def _choose_max_freq(
    ratio: float,
    available_raw: Optional[str],
    cpuinfo_max_raw: Optional[str] = None,
) -> Optional[str]:
    freqs = _parse_sorted_ints(available_raw)
    if freqs:
        if ratio >= 1.0:
            return str(freqs[-1])
        idx = max(0, min(len(freqs) - 1, int((len(freqs) - 1) * ratio)))
        return str(freqs[idx])
    if ratio >= 1.0 and cpuinfo_max_raw and cpuinfo_max_raw.isdigit():
        return cpuinfo_max_raw
    return None


def _choose_min_freq(
    target_max: int,
    available_raw: Optional[str],
    min_bound_raw: Optional[str] = None,
) -> str:
    freqs = _parse_sorted_ints(available_raw)
    if freqs and freqs[0] <= target_max:
        return str(freqs[0])
    min_bound = _parse_int(min_bound_raw)
    if min_bound is not None and min_bound <= target_max:
        return str(min_bound)
    return str(target_max)


def capture_baseline_snapshot(manifest: Mapping[str, Any]) -> Dict[str, Any]:
    """Build a snapshot of all verified writable cpufreq and devfreq controls."""
    cpu_snapshot: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for cpu_name, cinfo in manifest.get("cpufreq", {}).get("cpus", {}).items():
        attrs = cinfo.get("attributes", {})
        writable_attrs: Dict[str, Dict[str, Any]] = {}
        for attr_name in ("scaling_governor", "scaling_min_freq", "scaling_max_freq"):
            node = attrs.get(attr_name, {})
            if node.get("write_eligible") and node.get("value") is not None:
                writable_attrs[attr_name] = {
                    "path": node["path"],
                    "value": node["value"],
                }
        if writable_attrs:
            cpu_snapshot[cpu_name] = writable_attrs

    devfreq_snapshot: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for dev_name, dinfo in manifest.get("devfreq", {}).get("devices", {}).items():
        attrs = dinfo.get("attributes", {})
        writable_attrs = {}
        for attr_name in ("governor", "min_freq", "max_freq"):
            node = attrs.get(attr_name, {})
            if node.get("write_eligible") and node.get("value") is not None:
                writable_attrs[attr_name] = {
                    "path": node["path"],
                    "value": node["value"],
                }
        if writable_attrs:
            devfreq_snapshot[dev_name] = writable_attrs

    return {
        "utc": utc_iso(),
        "cpufreq": cpu_snapshot,
        "devfreq": devfreq_snapshot,
    }


def plan_profile_writes(
    profile_name: str, manifest: Mapping[str, Any]
) -> List[Dict[str, str]]:
    """Compute ordered list of sysfs writes using ONLY probed write-eligible nodes."""
    if profile_name not in PROFILE_SPECS:
        raise ValueError(
            f"Unsupported profile {profile_name!r}; expected one of {PROFILES}"
        )
    spec = PROFILE_SPECS[profile_name]
    writes: List[Dict[str, str]] = []

    for cpu_name, cinfo in manifest.get("cpufreq", {}).get("cpus", {}).items():
        attrs = cinfo.get("attributes", {})
        gov_node = attrs.get("scaling_governor", {})
        avail_gov = attrs.get("scaling_available_governors", {}).get("value")
        if gov_node.get("write_eligible"):
            target_gov = _choose_governor(spec["cpu_governors"], avail_gov)
            if target_gov:
                writes.append(
                    {
                        "domain": "cpufreq",
                        "device": cpu_name,
                        "attribute": "scaling_governor",
                        "path": gov_node["path"],
                        "value": target_gov,
                    }
                )
        max_node = attrs.get("scaling_max_freq", {})
        if max_node.get("write_eligible"):
            avail_freqs_raw = attrs.get("scaling_available_frequencies", {}).get("value")
            target_max = _choose_max_freq(
                spec["cpu_max_freq_ratio"],
                avail_freqs_raw,
                attrs.get("cpuinfo_max_freq", {}).get("value"),
            )
            if target_max:
                min_node = attrs.get("scaling_min_freq", {})
                target_max_int = _parse_int(target_max)
                cur_min_int = _parse_int(min_node.get("value"))
                if (
                    target_max_int is not None
                    and cur_min_int is not None
                    and target_max_int < cur_min_int
                ):
                    if min_node.get("write_eligible"):
                        target_min = _choose_min_freq(
                            target_max_int,
                            avail_freqs_raw,
                            attrs.get("cpuinfo_min_freq", {}).get("value"),
                        )
                        writes.append(
                            {
                                "domain": "cpufreq",
                                "device": cpu_name,
                                "attribute": "scaling_min_freq",
                                "path": min_node["path"],
                                "value": target_min,
                            }
                        )
                    else:
                        target_max = str(cur_min_int)
                writes.append(
                    {
                        "domain": "cpufreq",
                        "device": cpu_name,
                        "attribute": "scaling_max_freq",
                        "path": max_node["path"],
                        "value": target_max,
                    }
                )

    for dev_name, dinfo in manifest.get("devfreq", {}).get("devices", {}).items():
        attrs = dinfo.get("attributes", {})
        gov_node = attrs.get("governor", {})
        avail_gov = attrs.get("available_governors", {}).get("value")
        if gov_node.get("write_eligible"):
            target_gov = _choose_governor(spec["devfreq_governors"], avail_gov)
            if target_gov:
                writes.append(
                    {
                        "domain": "devfreq",
                        "device": dev_name,
                        "attribute": "governor",
                        "path": gov_node["path"],
                        "value": target_gov,
                    }
                )
        max_node = attrs.get("max_freq", {})
        if max_node.get("write_eligible"):
            avail_freqs_raw = attrs.get("available_frequencies", {}).get("value")
            target_max = _choose_max_freq(
                spec["devfreq_max_freq_ratio"],
                avail_freqs_raw,
            )
            if target_max:
                min_node = attrs.get("min_freq", {})
                target_max_int = _parse_int(target_max)
                cur_min_int = _parse_int(min_node.get("value"))
                if (
                    target_max_int is not None
                    and cur_min_int is not None
                    and target_max_int < cur_min_int
                ):
                    if min_node.get("write_eligible"):
                        target_min = _choose_min_freq(
                            target_max_int,
                            avail_freqs_raw,
                        )
                        writes.append(
                            {
                                "domain": "devfreq",
                                "device": dev_name,
                                "attribute": "min_freq",
                                "path": min_node["path"],
                                "value": target_min,
                            }
                        )
                    else:
                        target_max = str(cur_min_int)
                writes.append(
                    {
                        "domain": "devfreq",
                        "device": dev_name,
                        "attribute": "max_freq",
                        "path": max_node["path"],
                        "value": target_max,
                    }
                )

    return writes


def restore_snapshot(
    snapshot: Mapping[str, Any],
    write_fn: Callable[[str, str], Tuple[bool, Optional[str]]] = safe_write_text,
) -> Dict[str, Any]:
    """Restore all snapshotted cpufreq and devfreq attributes cleanly."""
    restored: List[Dict[str, str]] = []
    errors: List[Dict[str, str]] = []

    def _restore_domain(
        domain: str,
        items: Mapping[str, Mapping[str, Mapping[str, str]]],
        attr_order: Sequence[str],
    ) -> None:
        for dev_name, attrs in items.items():
            pending_retry: List[Tuple[str, str, str]] = []
            for attr_name in attr_order:
                entry = attrs.get(attr_name)
                if not entry:
                    continue
                ok, err = write_fn(entry["path"], entry["value"])
                if ok:
                    restored.append(
                        {
                            "domain": domain,
                            "device": dev_name,
                            "attribute": attr_name,
                            "path": entry["path"],
                            "value": entry["value"],
                        }
                    )
                else:
                    pending_retry.append((attr_name, entry["path"], entry["value"]))
            # Retry any failed bound write once after sibling min/max bounds were restored
            for attr_name, path, val in pending_retry:
                ok, err = write_fn(path, val)
                if ok:
                    restored.append(
                        {
                            "domain": domain,
                            "device": dev_name,
                            "attribute": attr_name,
                            "path": path,
                            "value": val,
                        }
                    )
                else:
                    errors.append(
                        {
                            "domain": domain,
                            "device": dev_name,
                            "attribute": attr_name,
                            "path": path,
                            "error": err or "write_failed",
                        }
                    )

    _restore_domain(
        "cpufreq",
        snapshot.get("cpufreq", {}),
        ("scaling_governor", "scaling_max_freq", "scaling_min_freq"),
    )
    _restore_domain(
        "devfreq",
        snapshot.get("devfreq", {}),
        ("governor", "max_freq", "min_freq"),
    )

    return {
        "restored_count": len(restored),
        "error_count": len(errors),
        "restored": restored,
        "errors": errors,
    }


def _compute_delta(
    current: Optional[float], baseline: Optional[float]
) -> Optional[float]:
    if current is None or baseline is None:
        return None
    return round(current - baseline, 2)


class PowerProfileSession:
    """Managed Stage 2 profile session with deadman timer and automatic restoration."""

    def __init__(
        self,
        *,
        profile: str,
        deadman_seconds: float = DEFAULT_DEADMAN_SECONDS,
        interval_seconds: float = 5.0,
        max_temp_c: float = DEFAULT_MAX_TEMP_C,
        critical_temp_c: float = DEFAULT_CRITICAL_TEMP_C,
        sys_root: str = "/sys",
        proc_root: str = "/proc",
        lock_path: str = DEFAULT_LOCK_PATH,
        snapshot_path: str = DEFAULT_SNAPSHOT_PATH,
        log_path: str = DEFAULT_PROFILE_LOG_PATH,
        env: Optional[Mapping[str, str]] = None,
        access_fn: Callable[[str, int], bool] = os.access,
        write_fn: Callable[[str, str], Tuple[bool, Optional[str]]] = safe_write_text,
        install_signals: bool = True,
    ) -> None:
        if profile not in PROFILES:
            raise ValueError(f"Unsupported profile {profile!r}; expected one of {PROFILES}")
        if deadman_seconds <= 0:
            raise ValueError("deadman_seconds must be strictly positive (> 0)")
        if max_temp_c <= 0:
            raise ValueError("max_temp_c must be strictly positive (> 0)")
        if critical_temp_c < max_temp_c:
            raise ValueError("critical_temp_c must be >= max_temp_c")

        self.profile = profile
        self.deadman_seconds = float(deadman_seconds)
        self.interval_seconds = max(0.05, float(interval_seconds))
        self.max_temp_c = float(max_temp_c)
        self.critical_temp_c = float(critical_temp_c)
        self.sys_root = sys_root
        self.proc_root = proc_root
        self.lock_path = lock_path
        self.snapshot_path = snapshot_path
        self.log_path = log_path
        self.env = env
        self.access_fn = access_fn
        self.write_fn = write_fn
        self.install_signals = install_signals

        self._restore_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._snapshot: Optional[Dict[str, Any]] = None
        self._restored = False
        self._restore_result: Optional[Dict[str, Any]] = None
        self._exit_reason = "completed"
        self._deadman_timer: Optional[threading.Timer] = None
        self._prev_sigint: Any = None
        self._prev_sigterm: Any = None

    def _apply_writes(
        self, planned_writes: Sequence[Mapping[str, str]]
    ) -> Tuple[List[Dict[str, str]], List[Dict[str, str]], bool]:
        """Apply planned sysfs writes while synchronizing each write on ``_restore_lock``."""
        applied: List[Dict[str, str]] = []
        write_errors: List[Dict[str, str]] = []
        aborted = False
        for item in planned_writes:
            with self._restore_lock:
                if self._restored or self._stop_event.is_set():
                    aborted = True
                    break
                ok, err = self.write_fn(item["path"], item["value"])
            if ok:
                applied.append(dict(item))
            else:
                write_errors.append({**item, "error": err or "write_failed"})
                break
        return applied, write_errors, aborted

    def restore_baseline(self, trigger: str = "exit") -> Optional[Dict[str, Any]]:
        """Idempotently restore baseline governors and frequency limits."""
        with self._restore_lock:
            if self._restored or self._snapshot is None:
                return self._restore_result
            self._restored = True
            res = restore_snapshot(self._snapshot, write_fn=self.write_fn)
            res["trigger"] = trigger
            res["utc"] = utc_iso()
            self._restore_result = res
            try:
                append_jsonl(
                    self.log_path,
                    {
                        "event": "baseline_restored",
                        "profile": self.profile,
                        "trigger": trigger,
                        "restored_count": res["restored_count"],
                        "error_count": res["error_count"],
                        "utc": res["utc"],
                    },
                )
            except OSError:
                pass
            return res

    def _on_deadman(self) -> None:
        self._exit_reason = "deadman_timeout"
        self._stop_event.set()
        self.restore_baseline(trigger="deadman_timeout")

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

    def run(self, *, duration_seconds: Optional[float] = None) -> Dict[str, Any]:
        """Run the full Stage 2 profile session and restore baseline before returning."""
        now = utc_iso()
        if not is_opt_in_enabled(self.env):
            return {
                "stage": "stage2_profile",
                "profile": self.profile,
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
                "stage": "stage2_profile",
                "profile": self.profile,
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
                "stage": "stage2_profile",
                "profile": self.profile,
                "status": STATUS_STANDBY,
                "reason": STANDBY_LOCK_CONTENTION,
                "error": str(exc),
                "utc": now,
            }
        except OSError as exc:
            return {
                "stage": "stage2_profile",
                "profile": self.profile,
                "status": STATUS_STANDBY,
                "reason": STANDBY_WRITE_ERROR,
                "error": f"{type(exc).__name__}: {exc}",
                "utc": now,
            }

        atexit_registered = False
        try:
            manifest = run_capability_probe(
                sys_root=self.sys_root,
                proc_root=self.proc_root,
                env=self.env,
                access_fn=self.access_fn,
            )
            if manifest.get("status") != STATUS_OK:
                return {
                    "stage": "stage2_profile",
                    "profile": self.profile,
                    "status": STATUS_STANDBY,
                    "reason": manifest.get("reason", STANDBY_SYSFS_UNAVAILABLE),
                    "utc": utc_iso(),
                }

            snapshot = capture_baseline_snapshot(manifest)
            planned_writes = plan_profile_writes(self.profile, manifest)
            if not planned_writes:
                return {
                    "stage": "stage2_profile",
                    "profile": self.profile,
                    "status": STATUS_STANDBY,
                    "reason": STANDBY_NO_WRITABLE_CONTROLS,
                    "utc": utc_iso(),
                    "message": "No probed writable cpufreq or devfreq controls available.",
                }

            # Persist baseline snapshot BEFORE mutating any sysfs node
            try:
                atomic_write_json(self.snapshot_path, snapshot)
            except OSError as exc:
                return {
                    "stage": "stage2_profile",
                    "profile": self.profile,
                    "status": STATUS_STANDBY,
                    "reason": STANDBY_WRITE_ERROR,
                    "error": f"Failed to persist baseline snapshot: {exc}",
                    "utc": utc_iso(),
                }

            self._snapshot = snapshot
            atexit.register(self.restore_baseline, "atexit")
            atexit_registered = True
            self._register_signals()

            baseline_telemetry = sample_telemetry(sys_root=self.sys_root)

            # Start mandatory deadman timer before writing sysfs
            self._deadman_timer = threading.Timer(
                self.deadman_seconds, self._on_deadman
            )
            self._deadman_timer.daemon = True
            self._deadman_timer.start()

            applied, write_errors, aborted_during_apply = self._apply_writes(
                planned_writes
            )

            if write_errors:
                self._exit_reason = "write_error_rollback"
                restore_res = self.restore_baseline(trigger="write_error_rollback")
                return {
                    "stage": "stage2_profile",
                    "profile": self.profile,
                    "status": STATUS_STANDBY,
                    "reason": STANDBY_WRITE_ERROR,
                    "utc": utc_iso(),
                    "applied_before_error": applied,
                    "write_errors": write_errors,
                    "restore": restore_res,
                }

            if not aborted_during_apply:
                try:
                    append_jsonl(
                        self.log_path,
                        {
                            "event": "profile_applied",
                            "profile": self.profile,
                            "deadman_seconds": self.deadman_seconds,
                            "max_temp_c": self.max_temp_c,
                            "critical_temp_c": self.critical_temp_c,
                            "applied_count": len(applied),
                            "baseline_mW": baseline_telemetry["mW"],
                            "baseline_max_temp_c": baseline_telemetry["max_temp_c"],
                            "utc": utc_iso(),
                        },
                    )
                except OSError:
                    pass

            # Hold session until duration elapses, signal arrives, deadman fires,
            # or thermal ceiling triggers abort
            hold_seconds = (
                self.deadman_seconds
                if duration_seconds is None
                else min(float(duration_seconds), self.deadman_seconds)
            )
            deadline = time.monotonic() + max(0.0, hold_seconds)
            sample_count = 0
            mw_deltas: List[float] = []
            temp_deltas: List[float] = []
            hot_streak = 0
            thermal_stepdowns: List[Dict[str, Any]] = []

            while not self._stop_event.is_set():
                snap = sample_telemetry(sys_root=self.sys_root)
                delta_mw = _compute_delta(snap["mW"], baseline_telemetry["mW"])
                delta_temp = _compute_delta(
                    snap["max_temp_c"], baseline_telemetry["max_temp_c"]
                )
                if delta_mw is not None:
                    mw_deltas.append(delta_mw)
                if delta_temp is not None:
                    temp_deltas.append(delta_temp)
                try:
                    append_jsonl(
                        self.log_path,
                        {
                            "event": "profile_sample",
                            "profile": self.profile,
                            "sample_index": sample_count,
                            "mW": snap["mW"],
                            "delta_mW": delta_mw,
                            "max_temp_c": snap["max_temp_c"],
                            "delta_max_temp_c": delta_temp,
                            "cpu_governors": snap["cpu_governors"],
                            "devfreq_governors": snap["devfreq_governors"],
                            "utc": snap["utc"],
                        },
                    )
                except OSError:
                    pass
                sample_count += 1

                cur_temp = snap["max_temp_c"]
                if cur_temp is not None and cur_temp >= self.critical_temp_c:
                    try:
                        append_jsonl(
                            self.log_path,
                            {
                                "event": "thermal_abort",
                                "profile": self.profile,
                                "max_temp_c": cur_temp,
                                "threshold_c": self.critical_temp_c,
                                "reason": "critical_temp_c_reached",
                                "utc": utc_iso(),
                            },
                        )
                    except OSError:
                        pass
                    self._exit_reason = "thermal_ceiling"
                    self._stop_event.set()
                    self.restore_baseline(trigger="thermal_ceiling")
                    break
                elif cur_temp is not None and cur_temp >= self.max_temp_c:
                    hot_streak += 1
                    if hot_streak >= THERMAL_STEPDOWN_HYSTERESIS:
                        hot_streak = 0
                        next_profile = THERMAL_STEPDOWN_NEXT.get(self.profile)
                        if next_profile is None:
                            try:
                                append_jsonl(
                                    self.log_path,
                                    {
                                        "event": "thermal_abort",
                                        "profile": self.profile,
                                        "max_temp_c": cur_temp,
                                        "threshold_c": self.max_temp_c,
                                        "reason": "max_temp_c_exceeded_in_lowest_profile",
                                        "utc": utc_iso(),
                                    },
                                )
                            except OSError:
                                pass
                            self._exit_reason = "thermal_ceiling"
                            self._stop_event.set()
                            self.restore_baseline(trigger="thermal_ceiling")
                            break
                        step_writes = plan_profile_writes(next_profile, manifest)
                        step_applied, step_errors, step_aborted = self._apply_writes(
                            step_writes
                        )
                        if step_aborted:
                            break
                        if step_errors:
                            self._exit_reason = "write_error_rollback"
                            self._stop_event.set()
                            self.restore_baseline(trigger="write_error_rollback")
                            break
                        prev_profile = self.profile
                        self.profile = next_profile
                        step_event = {
                            "event": "thermal_stepdown",
                            "from_profile": prev_profile,
                            "to_profile": next_profile,
                            "max_temp_c": cur_temp,
                            "threshold_c": self.max_temp_c,
                            "applied_count": len(step_applied),
                            "utc": utc_iso(),
                        }
                        thermal_stepdowns.append(step_event)
                        try:
                            append_jsonl(self.log_path, step_event)
                        except OSError:
                            pass
                else:
                    hot_streak = 0

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if duration_seconds is None or duration_seconds >= self.deadman_seconds:
                        # Let deadman timer or deadline mark clean expiry
                        self._exit_reason = "deadman_timeout"
                    break
                self._stop_event.wait(timeout=min(self.interval_seconds, remaining))

            restore_res = self.restore_baseline(trigger=self._exit_reason)
            return {
                "stage": "stage2_profile",
                "profile": self.profile,
                "status": STATUS_OK,
                "reason": self._exit_reason,
                "utc": utc_iso(),
                "deadman_seconds": self.deadman_seconds,
                "max_temp_c": self.max_temp_c,
                "critical_temp_c": self.critical_temp_c,
                "snapshot_path": self.snapshot_path,
                "log_path": self.log_path,
                "applied_count": len(applied),
                "applied": applied,
                "thermal_stepdowns": thermal_stepdowns,
                "samples": sample_count,
                "baseline_mW": baseline_telemetry["mW"],
                "baseline_max_temp_c": baseline_telemetry["max_temp_c"],
                "mean_delta_mW": (
                    round(sum(mw_deltas) / len(mw_deltas), 2) if mw_deltas else None
                ),
                "mean_delta_max_temp_c": (
                    round(sum(temp_deltas) / len(temp_deltas), 2)
                    if temp_deltas
                    else None
                ),
                "restore": restore_res,
            }
        finally:
            if self._deadman_timer is not None:
                self._deadman_timer.cancel()
            self.restore_baseline(trigger=self._exit_reason)
            self._unregister_signals()
            if atexit_registered:
                try:
                    atexit.unregister(self.restore_baseline)
                except Exception:
                    pass
            lock.release()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Stage 2 opt-in power profile switcher with mandatory deadman timer "
            "and automatic baseline restoration (requires DECK_LAB_POWER_PROFILE=1)."
        )
    )
    parser.add_argument(
        "--profile",
        required=True,
        choices=PROFILES,
        help="Target power profile.",
    )
    parser.add_argument(
        "--deadman-seconds",
        type=float,
        default=DEFAULT_DEADMAN_SECONDS,
        help=f"Mandatory deadman timeout in seconds (must be > 0, default: {DEFAULT_DEADMAN_SECONDS}).",
    )
    parser.add_argument(
        "--duration-seconds",
        type=float,
        default=None,
        help="Optional session duration <= deadman-seconds (defaults to deadman-seconds).",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=5.0,
        help="Telemetry sampling interval in seconds (default: 5.0).",
    )
    parser.add_argument(
        "--max-temp-c",
        type=float,
        default=DEFAULT_MAX_TEMP_C,
        help=(
            "Thermal ceiling in Celsius triggering profile step-down after "
            f"2 consecutive samples (default: {DEFAULT_MAX_TEMP_C})."
        ),
    )
    parser.add_argument(
        "--critical-temp-c",
        type=float,
        default=DEFAULT_CRITICAL_TEMP_C,
        help=(
            "Critical thermal threshold in Celsius triggering immediate "
            f"baseline restoration (default: {DEFAULT_CRITICAL_TEMP_C})."
        ),
    )
    parser.add_argument("--sys-root", default="/sys", help="Sysfs root path.")
    parser.add_argument("--proc-root", default="/proc", help="Procfs root path.")
    parser.add_argument(
        "--lock-path",
        default=DEFAULT_LOCK_PATH,
        help=f"Single-writer flock path (default: {DEFAULT_LOCK_PATH}).",
    )
    parser.add_argument(
        "--snapshot-path",
        default=DEFAULT_SNAPSHOT_PATH,
        help=f"Baseline snapshot JSON path (default: {DEFAULT_SNAPSHOT_PATH}).",
    )
    parser.add_argument(
        "--log-path",
        default=DEFAULT_PROFILE_LOG_PATH,
        help=f"Session JSONL log path (default: {DEFAULT_PROFILE_LOG_PATH}).",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.deadman_seconds <= 0:
        print(
            json.dumps(
                {
                    "stage": "stage2_profile",
                    "status": STATUS_STANDBY,
                    "reason": "invalid_deadman_seconds",
                    "message": "--deadman-seconds must be strictly positive (> 0).",
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 2
    if args.max_temp_c <= 0 or args.critical_temp_c < args.max_temp_c:
        print(
            json.dumps(
                {
                    "stage": "stage2_profile",
                    "status": STATUS_STANDBY,
                    "reason": "invalid_thermal_thresholds",
                    "message": "--max-temp-c must be > 0 and --critical-temp-c must be >= --max-temp-c.",
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 2
    session = PowerProfileSession(
        profile=args.profile,
        deadman_seconds=args.deadman_seconds,
        interval_seconds=args.interval,
        max_temp_c=args.max_temp_c,
        critical_temp_c=args.critical_temp_c,
        sys_root=args.sys_root,
        proc_root=args.proc_root,
        lock_path=args.lock_path,
        snapshot_path=args.snapshot_path,
        log_path=args.log_path,
    )
    result = session.run(duration_seconds=args.duration_seconds)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
