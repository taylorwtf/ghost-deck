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
import errno
import json
import os
import re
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
    DEFAULT_DEADMAN_SECONDS,
    DEFAULT_PROFILES_LOCK_NAME,
    ENV_OPT_IN,
    MODULE_NAME,
    PROFILES,
    STANDBY_LOCK_CONTENTION,
    STANDBY_NO_WRITABLE_CONTROLS,
    STANDBY_OPT_IN_DISABLED,
    STANDBY_SYSFS_UNAVAILABLE,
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
    check_sysfs_available,
    is_opt_in_enabled,
    safe_write_text,
    utc_iso,
    validate_finite_seconds,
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


def _parse_int(raw: Any) -> Optional[int]:
    if not isinstance(raw, str):
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        return int(stripped)
    except ValueError:
        return None


def _clamp_max_freq_for_min(
    current_min_int: int,
    available_raw: Optional[str],
) -> str:
    for freq in _parse_sorted_ints(available_raw):
        if freq >= current_min_int:
            return str(freq)
    return str(current_min_int)


def _plan_freq_bound_writes(
    *,
    domain: str,
    device: str,
    min_attr: str,
    max_attr: str,
    min_node: Any,
    max_node: Any,
    target_max: str,
    available_raw: Optional[str],
) -> List[Dict[str, str]]:
    """Plan max frequency write, lowering or clamping around an elevated min bound."""
    target_max_int = _parse_int(target_max)
    current_min_int = (
        _parse_int(min_node.get("value")) if isinstance(min_node, Mapping) else None
    )
    if (
        current_min_int is not None
        and target_max_int is not None
        and current_min_int > target_max_int
    ):
        if _has_writable_baseline(min_node):
            return [
                {
                    "domain": domain,
                    "device": device,
                    "attribute": min_attr,
                    "path": min_node["path"],
                    "value": target_max,
                },
                {
                    "domain": domain,
                    "device": device,
                    "attribute": max_attr,
                    "path": max_node["path"],
                    "value": target_max,
                },
            ]
        target_max = _clamp_max_freq_for_min(current_min_int, available_raw)

    return [
        {
            "domain": domain,
            "device": device,
            "attribute": max_attr,
            "path": max_node["path"],
            "value": target_max,
        }
    ]


def _has_writable_baseline(node: Any) -> bool:
    """Return True only when a probed sysfs node is write-eligible with a string baseline."""
    return (
        isinstance(node, Mapping)
        and bool(node.get("write_eligible"))
        and isinstance(node.get("value"), str)
    )


def capture_baseline_snapshot(manifest: Mapping[str, Any]) -> Dict[str, Any]:
    """Build a snapshot of all verified writable cpufreq and devfreq controls."""
    cpu_snapshot: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for cpu_name, cinfo in manifest.get("cpufreq", {}).get("cpus", {}).items():
        attrs = cinfo.get("attributes", {})
        writable_attrs: Dict[str, Dict[str, Any]] = {}
        for attr_name in ("scaling_governor", "scaling_min_freq", "scaling_max_freq"):
            node = attrs.get(attr_name, {})
            if _has_writable_baseline(node):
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
            if _has_writable_baseline(node):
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


_CPU_DEVICE_RE = re.compile(r"^cpu\d+$")

_ALLOWED_SNAPSHOT_ATTRS: Mapping[str, Tuple[str, ...]] = {
    "cpufreq": ("scaling_governor", "scaling_max_freq", "scaling_min_freq"),
    "devfreq": ("governor", "max_freq", "min_freq"),
}


def _validate_snapshot_control_path(
    domain: str,
    dev_name: Any,
    attr_name: Any,
    path_val: Any,
    sys_root: str,
) -> Optional[str]:
    """Validate a snapshot control path against allowed domain attributes and sys_root."""
    allowed_attrs = _ALLOWED_SNAPSHOT_ATTRS.get(domain)
    if allowed_attrs is None:
        return f"Unsupported baseline snapshot domain {domain!r}"
    if (
        not isinstance(dev_name, str)
        or not dev_name
        or dev_name in (".", "..")
        or "\x00" in dev_name
        or "/" in dev_name
        or os.sep in dev_name
        or (os.altsep is not None and os.altsep in dev_name)
    ):
        return f"Invalid baseline snapshot device name {dev_name!r} in {domain!r}"
    if domain == "cpufreq" and not _CPU_DEVICE_RE.match(dev_name):
        return f"Invalid cpufreq device name {dev_name!r}"
    if not isinstance(attr_name, str) or attr_name not in allowed_attrs:
        return (
            f"Disallowed baseline snapshot attribute {attr_name!r} in "
            f"{domain}/{dev_name}"
        )
    if not isinstance(path_val, str) or not path_val or "\x00" in path_val:
        return (
            f"Baseline snapshot attribute {attr_name!r} in {domain}/{dev_name} "
            f"missing valid 'path'"
        )
    if ".." in Path(path_val).parts:
        return (
            f"Baseline snapshot path for {domain}/{dev_name}/{attr_name} "
            f"must not contain '..' traversal segments: {path_val}"
        )
    if os.path.basename(path_val) != attr_name:
        return (
            f"Baseline snapshot path basename must match attribute {attr_name!r}: "
            f"{path_val}"
        )

    abs_sys_root = os.path.abspath(sys_root)
    if domain == "cpufreq":
        expected_path = os.path.abspath(
            os.path.join(
                abs_sys_root, "devices", "system", "cpu", dev_name, "cpufreq", attr_name
            )
        )
    else:
        expected_path = os.path.abspath(
            os.path.join(abs_sys_root, "class", "devfreq", dev_name, attr_name)
        )
    if os.path.abspath(path_val) != expected_path:
        return (
            f"Baseline snapshot path for {domain}/{dev_name}/{attr_name} "
            f"outside expected sys_root control path: {path_val}"
        )

    if os.path.islink(path_val):
        return (
            f"Refusing leaf symlink target for {domain}/{dev_name}/{attr_name}: "
            f"{path_val}"
        )

    real_sys_root = os.path.realpath(sys_root)
    real_target = os.path.realpath(path_val)
    try:
        common = os.path.commonpath([real_sys_root, real_target])
    except ValueError:
        common = ""
    if common != real_sys_root or real_target == real_sys_root:
        return (
            f"Baseline snapshot path for {domain}/{dev_name}/{attr_name} "
            f"resolves outside sys_root {real_sys_root!r}: {real_target}"
        )
    if os.path.basename(real_target) != attr_name:
        return (
            f"Resolved baseline snapshot path basename must match {attr_name!r}: "
            f"{real_target}"
        )
    return None


def load_baseline_snapshot(
    snapshot_path: str,
    sys_root: str = "/sys",
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Read and validate a persisted baseline snapshot JSON file."""
    if os.path.islink(snapshot_path):
        return None, f"Refusing to load symlink baseline snapshot: {snapshot_path}"

    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK

    fd: Optional[int] = None
    try:
        fd = os.open(snapshot_path, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, f"Baseline snapshot must be a regular file: {snapshot_path}"
        handle = os.fdopen(fd, "r", encoding="utf-8")
        fd = None
        with handle:
            data = json.load(handle)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, f"Refusing to load symlink baseline snapshot: {snapshot_path}"
        return None, f"{type(exc).__name__}: {exc}"
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    if not isinstance(data, dict):
        return None, "Baseline snapshot root must be a JSON object"

    entry_count = 0
    for domain in ("cpufreq", "devfreq"):
        domain_val = data.get(domain)
        if not isinstance(domain_val, dict):
            return None, f"Baseline snapshot field {domain!r} must be a JSON object"
        for dev_name, attrs in domain_val.items():
            if not isinstance(dev_name, str) or not isinstance(attrs, dict):
                return (
                    None,
                    f"Baseline snapshot device entry in {domain!r} must be an object",
                )
            for attr_name, entry in attrs.items():
                if not isinstance(attr_name, str) or not isinstance(entry, dict):
                    return (
                        None,
                        f"Baseline snapshot attribute {attr_name!r} in {domain}/{dev_name} must be an object",
                    )
                path_val = entry.get("path")
                val = entry.get("value")
                path_err = _validate_snapshot_control_path(
                    domain, dev_name, attr_name, path_val, sys_root
                )
                if path_err is not None:
                    return None, path_err
                if not isinstance(val, str):
                    return (
                        None,
                        f"Baseline snapshot attribute {attr_name!r} in {domain}/{dev_name} missing valid 'value'",
                    )
                entry_count += 1

    if entry_count == 0:
        return None, "Baseline snapshot contains no restorable cpufreq or devfreq entries"

    return data, None


def _unlink_snapshot(snapshot_path: str) -> bool:
    """Remove a baseline snapshot file safely, returning True if absent afterward."""
    try:
        os.unlink(snapshot_path)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def plan_profile_writes(
    profile_name: str, manifest: Mapping[str, Any]
) -> List[Dict[str, str]]:
    """Compute ordered list of sysfs writes using ONLY probed write-eligible nodes with readable baselines."""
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
        if _has_writable_baseline(gov_node):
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
        if _has_writable_baseline(max_node):
            avail_freqs = attrs.get("scaling_available_frequencies", {}).get("value")
            target_max = _choose_max_freq(
                spec["cpu_max_freq_ratio"],
                avail_freqs,
                attrs.get("cpuinfo_max_freq", {}).get("value"),
            )
            if target_max:
                writes.extend(
                    _plan_freq_bound_writes(
                        domain="cpufreq",
                        device=cpu_name,
                        min_attr="scaling_min_freq",
                        max_attr="scaling_max_freq",
                        min_node=attrs.get("scaling_min_freq", {}),
                        max_node=max_node,
                        target_max=target_max,
                        available_raw=avail_freqs,
                    )
                )

    for dev_name, dinfo in manifest.get("devfreq", {}).get("devices", {}).items():
        attrs = dinfo.get("attributes", {})
        gov_node = attrs.get("governor", {})
        avail_gov = attrs.get("available_governors", {}).get("value")
        if _has_writable_baseline(gov_node):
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
        if _has_writable_baseline(max_node):
            avail_freqs = attrs.get("available_frequencies", {}).get("value")
            target_max = _choose_max_freq(
                spec["devfreq_max_freq_ratio"],
                avail_freqs,
            )
            if target_max:
                writes.extend(
                    _plan_freq_bound_writes(
                        domain="devfreq",
                        device=dev_name,
                        min_attr="min_freq",
                        max_attr="max_freq",
                        min_node=attrs.get("min_freq", {}),
                        max_node=max_node,
                        target_max=target_max,
                        available_raw=avail_freqs,
                    )
                )

    return writes


_FREQ_BOUND_MIN_TO_MAX: Mapping[Tuple[str, str], str] = {
    ("cpufreq", "scaling_min_freq"): "scaling_max_freq",
    ("devfreq", "min_freq"): "max_freq",
}


def _filter_writes_with_snapshot_coverage(
    planned_writes: Sequence[Mapping[str, str]],
    snapshot: Mapping[str, Any],
) -> List[Dict[str, str]]:
    """Keep only planned writes covered by a matching baseline snapshot entry."""
    covered: List[Dict[str, str]] = []
    uncovered_prereq_max: set[Tuple[str, str, str]] = set()
    for item in planned_writes:
        domain = item.get("domain")
        device = item.get("device")
        attribute = item.get("attribute")
        path = item.get("path")
        if not (
            isinstance(domain, str)
            and isinstance(device, str)
            and isinstance(attribute, str)
            and isinstance(path, str)
        ):
            continue
        if (domain, device, attribute) in uncovered_prereq_max:
            continue
        domain_entries = snapshot.get(domain)
        device_entries = (
            domain_entries.get(device) if isinstance(domain_entries, Mapping) else None
        )
        entry = (
            device_entries.get(attribute)
            if isinstance(device_entries, Mapping)
            else None
        )
        if (
            isinstance(entry, Mapping)
            and entry.get("path") == path
            and isinstance(entry.get("value"), str)
        ):
            covered.append(dict(item))
        else:
            paired_max = _FREQ_BOUND_MIN_TO_MAX.get((domain, attribute))
            if paired_max is not None:
                uncovered_prereq_max.add((domain, device, paired_max))
    return covered


def restore_snapshot(
    snapshot: Mapping[str, Any],
    write_fn: Callable[[str, str], Tuple[bool, Optional[str]]] = safe_write_text,
    sys_root: Optional[str] = None,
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
                path = entry.get("path")
                val = entry.get("value")
                if sys_root is not None:
                    path_err = _validate_snapshot_control_path(
                        domain, dev_name, attr_name, path, sys_root
                    )
                    if path_err is not None:
                        errors.append(
                            {
                                "domain": domain,
                                "device": dev_name,
                                "attribute": attr_name,
                                "path": str(path) if path is not None else "",
                                "error": path_err,
                            }
                        )
                        continue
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
                    pending_retry.append((attr_name, path, val))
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
        _ALLOWED_SNAPSHOT_ATTRS["cpufreq"],
    )
    _restore_domain(
        "devfreq",
        snapshot.get("devfreq", {}),
        _ALLOWED_SNAPSHOT_ATTRS["devfreq"],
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
        sys_root: str = "/sys",
        proc_root: str = "/proc",
        out_dir: Optional[str] = None,
        lock_path: Optional[str] = None,
        snapshot_path: Optional[str] = None,
        log_path: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        access_fn: Callable[[str, int], bool] = os.access,
        write_fn: Callable[[str, str], Tuple[bool, Optional[str]]] = safe_write_text,
        install_signals: bool = True,
    ) -> None:
        if profile not in PROFILES:
            raise ValueError(f"Unsupported profile {profile!r}; expected one of {PROFILES}")
        validated_deadman = validate_finite_seconds(
            deadman_seconds, "deadman_seconds", strictly_positive=True
        )
        validated_interval = validate_finite_seconds(
            interval_seconds, "interval_seconds"
        )

        resolved_out_dir = (
            out_dir if out_dir is not None else str(lab_runtime_dir(MODULE_NAME, env=env))
        )
        self.profile = profile
        self.deadman_seconds = validated_deadman
        self.interval_seconds = max(0.05, validated_interval)
        self.sys_root = sys_root
        self.proc_root = proc_root
        self.out_dir = resolved_out_dir
        self.lock_path = (
            lock_path
            if lock_path is not None
            else os.path.join(resolved_out_dir, DEFAULT_PROFILES_LOCK_NAME)
        )
        self.snapshot_path = (
            snapshot_path
            if snapshot_path is not None
            else os.path.join(resolved_out_dir, "baseline_snapshot.json")
        )
        self.log_path = (
            log_path
            if log_path is not None
            else os.path.join(resolved_out_dir, "profile_session.jsonl")
        )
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
        self._prev_sighup: Any = None

    def restore_baseline(self, trigger: str = "exit") -> Optional[Dict[str, Any]]:
        """Idempotently restore baseline governors and frequency limits."""
        with self._restore_lock:
            if self._restored or self._snapshot is None:
                return self._restore_result
            self._restored = True
            res = restore_snapshot(
                self._snapshot, write_fn=self.write_fn, sys_root=self.sys_root
            )
            res["trigger"] = trigger
            res["utc"] = utc_iso()
            if res["error_count"] == 0:
                _unlink_snapshot(self.snapshot_path)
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

    def run(self, *, duration_seconds: Optional[float] = None) -> Dict[str, Any]:
        """Run the full Stage 2 profile session and restore baseline before returning."""
        validated_duration: Optional[float] = (
            validate_finite_seconds(duration_seconds, "duration_seconds")
            if duration_seconds is not None
            else None
        )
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

            # Preserve an existing uncleaned baseline snapshot instead of overwriting it
            # with mutated live sysfs values (e.g. after a prior SIGKILL/OOM).
            if os.path.lexists(self.snapshot_path):
                snapshot, load_err = load_baseline_snapshot(
                    self.snapshot_path, sys_root=self.sys_root
                )
                if snapshot is None:
                    return {
                        "stage": "stage2_profile",
                        "profile": self.profile,
                        "status": STATUS_STANDBY,
                        "reason": STANDBY_WRITE_ERROR,
                        "error": f"Existing baseline snapshot is corrupt or unreadable: {load_err}",
                        "snapshot_path": self.snapshot_path,
                        "utc": utc_iso(),
                    }
                planned_writes = _filter_writes_with_snapshot_coverage(
                    planned_writes, snapshot
                )
                if not planned_writes:
                    return {
                        "stage": "stage2_profile",
                        "profile": self.profile,
                        "status": STATUS_STANDBY,
                        "reason": STANDBY_NO_WRITABLE_CONTROLS,
                        "snapshot_path": self.snapshot_path,
                        "utc": utc_iso(),
                        "message": "No probed writable cpufreq or devfreq controls covered by baseline snapshot.",
                    }
            else:
                snapshot = capture_baseline_snapshot(manifest)
                planned_writes = _filter_writes_with_snapshot_coverage(
                    planned_writes, snapshot
                )
                if not planned_writes:
                    return {
                        "stage": "stage2_profile",
                        "profile": self.profile,
                        "status": STATUS_STANDBY,
                        "reason": STANDBY_NO_WRITABLE_CONTROLS,
                        "utc": utc_iso(),
                        "message": "No probed writable cpufreq or devfreq controls covered by baseline snapshot.",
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

            applied: List[Dict[str, str]] = []
            write_errors: List[Dict[str, str]] = []
            apply_interrupted = False
            for item in planned_writes:
                with self._restore_lock:
                    if self._stop_event.is_set() or self._restored:
                        apply_interrupted = True
                        break
                    ok, err = self.write_fn(item["path"], item["value"])
                if ok:
                    applied.append(item)
                else:
                    write_errors.append({**item, "error": err or "write_failed"})
                    break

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

            if not (apply_interrupted or self._stop_event.is_set() or self._restored):
                try:
                    append_jsonl(
                        self.log_path,
                        {
                            "event": "profile_applied",
                            "profile": self.profile,
                            "deadman_seconds": self.deadman_seconds,
                            "applied_count": len(applied),
                            "baseline_mW": baseline_telemetry["mW"],
                            "baseline_max_temp_c": baseline_telemetry["max_temp_c"],
                            "utc": utc_iso(),
                        },
                    )
                except OSError:
                    pass

            # Hold session until duration elapses, signal arrives, or deadman fires
            hold_seconds = (
                self.deadman_seconds
                if validated_duration is None
                else min(validated_duration, self.deadman_seconds)
            )
            deadline = time.monotonic() + max(0.0, hold_seconds)
            sample_count = 0
            mw_deltas: List[float] = []
            temp_deltas: List[float] = []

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

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if validated_duration is None or validated_duration >= self.deadman_seconds:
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
                "snapshot_path": self.snapshot_path,
                "log_path": self.log_path,
                "applied_count": len(applied),
                "applied": applied,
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


def restore_saved_baseline(
    *,
    sys_root: str = "/sys",
    proc_root: str = "/proc",
    out_dir: Optional[str] = None,
    lock_path: Optional[str] = None,
    snapshot_path: Optional[str] = None,
    log_path: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    write_fn: Callable[[str, str], Tuple[bool, Optional[str]]] = safe_write_text,
) -> Dict[str, Any]:
    """Replay a persisted baseline snapshot under the standard Stage 2 guardrails."""
    now = utc_iso()
    if not is_opt_in_enabled(env):
        return {
            "stage": "stage2_profile",
            "mode": "restore",
            "status": STATUS_STANDBY,
            "reason": STANDBY_OPT_IN_DISABLED,
            "opt_in_env": ENV_OPT_IN,
            "utc": now,
        }

    sysfs_status = check_sysfs_available(sys_root=sys_root, proc_root=proc_root)
    if not sysfs_status["available"]:
        return {
            "stage": "stage2_profile",
            "mode": "restore",
            "status": STATUS_STANDBY,
            "reason": STANDBY_SYSFS_UNAVAILABLE,
            "sysfs": sysfs_status,
            "utc": now,
        }

    resolved_out_dir = (
        out_dir if out_dir is not None else str(lab_runtime_dir(MODULE_NAME, env=env))
    )
    resolved_lock_path = (
        lock_path
        if lock_path is not None
        else os.path.join(resolved_out_dir, DEFAULT_PROFILES_LOCK_NAME)
    )
    resolved_snapshot_path = (
        snapshot_path
        if snapshot_path is not None
        else os.path.join(resolved_out_dir, "baseline_snapshot.json")
    )
    resolved_log_path = (
        log_path
        if log_path is not None
        else os.path.join(resolved_out_dir, "profile_session.jsonl")
    )

    lock = SingleInstanceLock(resolved_lock_path)
    try:
        lock.acquire()
    except LockBusyError as exc:
        return {
            "stage": "stage2_profile",
            "mode": "restore",
            "status": STATUS_STANDBY,
            "reason": STANDBY_LOCK_CONTENTION,
            "error": str(exc),
            "utc": now,
        }
    except OSError as exc:
        return {
            "stage": "stage2_profile",
            "mode": "restore",
            "status": STATUS_STANDBY,
            "reason": STANDBY_WRITE_ERROR,
            "error": f"{type(exc).__name__}: {exc}",
            "utc": now,
        }

    try:
        if not os.path.lexists(resolved_snapshot_path):
            return {
                "stage": "stage2_profile",
                "mode": "restore",
                "status": STATUS_STANDBY,
                "reason": "no_baseline_snapshot",
                "snapshot_path": resolved_snapshot_path,
                "message": "No baseline snapshot found to restore.",
                "utc": utc_iso(),
            }

        snapshot, load_err = load_baseline_snapshot(
            resolved_snapshot_path, sys_root=sys_root
        )
        if snapshot is None:
            return {
                "stage": "stage2_profile",
                "mode": "restore",
                "status": STATUS_STANDBY,
                "reason": STANDBY_WRITE_ERROR,
                "snapshot_path": resolved_snapshot_path,
                "error": f"Baseline snapshot is corrupt or unreadable: {load_err}",
                "utc": utc_iso(),
            }

        restore_res = restore_snapshot(snapshot, write_fn=write_fn, sys_root=sys_root)
        restore_res["trigger"] = "cli_restore"
        restore_res["utc"] = utc_iso()

        try:
            append_jsonl(
                resolved_log_path,
                {
                    "event": "baseline_restored",
                    "profile": None,
                    "trigger": "cli_restore",
                    "restored_count": restore_res["restored_count"],
                    "error_count": restore_res["error_count"],
                    "utc": restore_res["utc"],
                },
            )
        except OSError:
            pass

        if restore_res["error_count"] == 0:
            removed = _unlink_snapshot(resolved_snapshot_path)
            return {
                "stage": "stage2_profile",
                "mode": "restore",
                "status": STATUS_OK,
                "reason": "baseline_restored",
                "snapshot_path": resolved_snapshot_path,
                "log_path": resolved_log_path,
                "snapshot_removed": removed,
                "restore": restore_res,
                "utc": utc_iso(),
            }

        return {
            "stage": "stage2_profile",
            "mode": "restore",
            "status": STATUS_STANDBY,
            "reason": STANDBY_WRITE_ERROR,
            "snapshot_path": resolved_snapshot_path,
            "log_path": resolved_log_path,
            "snapshot_removed": False,
            "restore": restore_res,
            "utc": utc_iso(),
        }
    finally:
        lock.release()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Stage 2 opt-in power profile switcher with mandatory deadman timer "
            "and automatic baseline restoration (requires DECK_LAB_POWER_PROFILE=1)."
        )
    )
    mode_group = parser.add_mutually_exclusive_group(required=True)
    mode_group.add_argument(
        "--profile",
        choices=PROFILES,
        help="Target power profile.",
    )
    mode_group.add_argument(
        "--restore",
        action="store_true",
        help="Replay a persisted baseline snapshot and unlink it on clean restoration.",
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
    parser.add_argument("--sys-root", default="/sys", help="Sysfs root path.")
    parser.add_argument("--proc-root", default="/proc", help="Procfs root path.")
    default_out_dir = str(lab_runtime_dir(MODULE_NAME))
    default_lock_path = os.path.join(default_out_dir, DEFAULT_PROFILES_LOCK_NAME)
    default_snapshot_path = os.path.join(default_out_dir, "baseline_snapshot.json")
    default_log_path = os.path.join(default_out_dir, "profile_session.jsonl")
    parser.add_argument(
        "--out-dir",
        default=None,
        help=f"Output directory for lockfile, snapshot, and logs (default: {default_out_dir}).",
    )
    parser.add_argument(
        "--lock-path",
        default=None,
        help=f"Single-writer flock path (default: {default_lock_path}).",
    )
    parser.add_argument(
        "--snapshot-path",
        default=None,
        help=f"Baseline snapshot JSON path (default: {default_snapshot_path}).",
    )
    parser.add_argument(
        "--log-path",
        default=None,
        help=f"Session JSONL log path (default: {default_log_path}).",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.restore:
        result = restore_saved_baseline(
            sys_root=args.sys_root,
            proc_root=args.proc_root,
            out_dir=args.out_dir,
            lock_path=args.lock_path,
            snapshot_path=args.snapshot_path,
            log_path=args.log_path,
        )
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    try:
        validate_finite_seconds(
            args.deadman_seconds, "--deadman-seconds", strictly_positive=True
        )
    except ValueError as exc:
        print(
            json.dumps(
                {
                    "stage": "stage2_profile",
                    "status": STATUS_STANDBY,
                    "reason": "invalid_deadman_seconds",
                    "message": str(exc),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 2
    try:
        validate_finite_seconds(args.interval, "--interval")
        if args.duration_seconds is not None:
            validate_finite_seconds(args.duration_seconds, "--duration-seconds")
    except ValueError as exc:
        print(
            json.dumps(
                {
                    "stage": "stage2_profile",
                    "status": STATUS_STANDBY,
                    "reason": "invalid_timing_argument",
                    "message": str(exc),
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
        sys_root=args.sys_root,
        proc_root=args.proc_root,
        out_dir=args.out_dir,
        lock_path=args.lock_path,
        snapshot_path=args.snapshot_path,
        log_path=args.log_path,
    )
    result = session.run(duration_seconds=args.duration_seconds)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
