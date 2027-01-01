"""Regression tests for deadman/apply synchronization and frequency bound ordering."""

from __future__ import annotations

import json
import os
import signal
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab.power_profile import (
    ENV_OPT_IN,
    STATUS_OK,
)
from deck.lab.power_profile.io_utils import safe_write_text
from deck.lab.power_profile.probe import run_capability_probe
from deck.lab.power_profile.profiles import (
    PowerProfileSession,
    _filter_writes_with_snapshot_coverage,
    capture_baseline_snapshot,
    plan_profile_writes,
)


def _write_node(path: Path, content: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        os.chmod(path, 0o644)
    path.write_text(content, encoding="utf-8")
    os.chmod(path, mode)


def _build_sysfs(
    root: Path,
    *,
    cpu_min_freq: str = "652800",
    cpu_max_freq: str = "2016000",
    cpu_min_mode: int = 0o644,
    cpu_max_mode: int = 0o644,
    gpu_min_freq: str = "216000000",
    gpu_max_freq: str = "650000000",
    gpu_min_mode: int = 0o644,
    gpu_max_mode: int = 0o644,
) -> Path:
    """Create a synthetic sysfs layout for cpufreq, devfreq, and battery telemetry."""
    for cpu in ("cpu0", "cpu4"):
        cdir = root / "devices" / "system" / "cpu" / cpu / "cpufreq"
        _write_node(cdir / "scaling_governor", "interactive\n", 0o644)
        _write_node(
            cdir / "scaling_available_governors",
            "powersave interactive performance\n",
            0o444,
        )
        _write_node(cdir / "scaling_min_freq", f"{cpu_min_freq}\n", cpu_min_mode)
        _write_node(cdir / "scaling_max_freq", f"{cpu_max_freq}\n", cpu_max_mode)
        _write_node(cdir / "cpuinfo_min_freq", "652800\n", 0o444)
        _write_node(cdir / "cpuinfo_max_freq", "2016000\n", 0o444)
        _write_node(
            cdir / "scaling_available_frequencies",
            "652800 1036800 1401600 1689600 2016000\n",
            0o444,
        )

    gpu = root / "class" / "devfreq" / "1c00000.qcom,kgsl-3d0"
    _write_node(gpu / "governor", "msm-adreno-tz\n", 0o644)
    _write_node(
        gpu / "available_governors",
        "powersave simple_ondemand msm-adreno-tz performance\n",
        0o444,
    )
    _write_node(gpu / "min_freq", f"{gpu_min_freq}\n", gpu_min_mode)
    _write_node(gpu / "max_freq", f"{gpu_max_freq}\n", gpu_max_mode)
    _write_node(
        gpu / "available_frequencies",
        "216000000 320000000 400000000 510000000 650000000\n",
        0o444,
    )

    bat = root / "class" / "power_supply" / "battery"
    _write_node(bat / "capacity", "65\n", 0o444)
    _write_node(bat / "voltage_now", "4000000\n", 0o444)
    _write_node(bat / "current_now", "-450000\n", 0o444)
    _write_node(bat / "temp", "310\n", 0o444)
    _write_node(bat / "status", "Discharging\n", 0o444)
    return root


def _make_einval_write_fn(
    recorded: List[Tuple[str, str]],
):
    """Return a write_fn that enforces kernel min_freq <= max_freq invariants."""

    def _write_fn(path: str, value: str) -> Tuple[bool, Optional[str]]:
        recorded.append((path, value))
        p = Path(path)
        name = p.name
        sibling_map = {
            "scaling_max_freq": ("scaling_min_freq", "max"),
            "scaling_min_freq": ("scaling_max_freq", "min"),
            "max_freq": ("min_freq", "max"),
            "min_freq": ("max_freq", "min"),
        }
        if name in sibling_map:
            sibling_name, role = sibling_map[name]
            sibling_path = p.parent / sibling_name
            if sibling_path.exists():
                try:
                    new_val = int(value.strip())
                    sib_val = int(sibling_path.read_text(encoding="utf-8").strip())
                except (OSError, ValueError):
                    pass
                else:
                    if role == "max" and new_val < sib_val:
                        return False, "OSError: [Errno 22] Invalid argument"
                    if role == "min" and new_val > sib_val:
                        return False, "OSError: [Errno 22] Invalid argument"
        return safe_write_text(path, value)

    return _write_fn


class TestProfileApplySyncAndFreqBounds(unittest.TestCase):
    def test_deadman_firing_mid_apply_restores_all_controls_and_skips_profile_applied(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_sysfs(Path(tmp) / "sys")
            snap_path = os.path.join(tmp, "baseline_snapshot.json")
            log_path = os.path.join(tmp, "profile_session.jsonl")
            lock_path = os.path.join(tmp, "profiles.lock")

            first_write_entered = threading.Event()
            write_events: List[Tuple[str, str, bool]] = []
            session_holder: Dict[str, PowerProfileSession] = {}

            def slow_first_write(path: str, value: str) -> Tuple[bool, Optional[str]]:
                session = session_holder["session"]
                write_events.append((path, value, session._restored))
                if not first_write_entered.is_set():
                    first_write_entered.set()
                    # Hold the first write until the deadman timer fires and blocks on _restore_lock.
                    self.assertTrue(
                        session._stop_event.wait(timeout=3.0),
                        "Deadman timer did not fire while first write was active",
                    )
                return safe_write_text(path, value)

            session = PowerProfileSession(
                profile="burst",
                deadman_seconds=0.08,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=lock_path,
                snapshot_path=snap_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                write_fn=slow_first_write,
                install_signals=False,
            )
            session_holder["session"] = session

            res = session.run()
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["reason"], "deadman_timeout")
            self.assertEqual(res["applied_count"], 1)
            self.assertEqual(res["restore"]["error_count"], 0)
            self.assertFalse(os.path.exists(snap_path))

            # Only the first apply write occurred before restore; all remaining writes were restore writes.
            apply_writes = [ev for ev in write_events if not ev[2]]
            self.assertEqual(len(apply_writes), 1)

            # Every CPU and GPU governor and max_freq must be back at baseline.
            for cpu in ("cpu0", "cpu4"):
                cdir = sys_root / "devices/system/cpu" / cpu / "cpufreq"
                self.assertEqual(
                    (cdir / "scaling_governor").read_text(encoding="utf-8").strip(),
                    "interactive",
                )
                self.assertEqual(
                    (cdir / "scaling_max_freq").read_text(encoding="utf-8").strip(),
                    "2016000",
                )
            gpu_dir = sys_root / "class/devfreq/1c00000.qcom,kgsl-3d0"
            self.assertEqual(
                (gpu_dir / "governor").read_text(encoding="utf-8").strip(),
                "msm-adreno-tz",
            )
            self.assertEqual(
                (gpu_dir / "max_freq").read_text(encoding="utf-8").strip(),
                "650000000",
            )

            # profile_applied must not be logged when apply stopped early on deadman.
            log_entries = [
                json.loads(line)
                for line in Path(log_path).read_text(encoding="utf-8").splitlines()
            ]
            events = [entry["event"] for entry in log_entries]
            self.assertNotIn("profile_applied", events)
            self.assertIn("baseline_restored", events)
            restored_entries = [
                e for e in log_entries if e["event"] == "baseline_restored"
            ]
            self.assertEqual(restored_entries[-1]["trigger"], "deadman_timeout")

    def test_signal_interrupt_mid_apply_stops_writes_skips_profile_applied_and_restores(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_sysfs(Path(tmp) / "sys")
            snap_path = os.path.join(tmp, "baseline_snapshot.json")
            log_path = os.path.join(tmp, "profile_session.jsonl")
            lock_path = os.path.join(tmp, "profiles.lock")

            session_holder: Dict[str, PowerProfileSession] = {}
            signaled = False

            def signal_on_first_write(
                path: str, value: str
            ) -> Tuple[bool, Optional[str]]:
                nonlocal signaled
                ok, err = safe_write_text(path, value)
                if not signaled:
                    signaled = True
                    session_holder["session"]._on_signal(signal.SIGTERM, None)
                return ok, err

            session = PowerProfileSession(
                profile="burst",
                deadman_seconds=5.0,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=lock_path,
                snapshot_path=snap_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                write_fn=signal_on_first_write,
                install_signals=False,
            )
            session_holder["session"] = session

            res = session.run(duration_seconds=2.0)
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["reason"], "signal_SIGTERM")
            self.assertEqual(res["applied_count"], 1)
            self.assertEqual(res["restore"]["error_count"], 0)
            self.assertFalse(os.path.exists(snap_path))

            events = [
                json.loads(line)["event"]
                for line in Path(log_path).read_text(encoding="utf-8").splitlines()
            ]
            self.assertNotIn("profile_applied", events)
            self.assertIn("baseline_restored", events)
            self.assertEqual(
                (
                    sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_governor"
                ).read_text(encoding="utf-8").strip(),
                "interactive",
            )

    def test_elevated_writable_min_freq_plans_min_before_max_and_restores_baseline(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_sysfs(
                Path(tmp) / "sys",
                cpu_min_freq="1689600",
                gpu_min_freq="510000000",
            )
            manifest = run_capability_probe(
                sys_root=str(sys_root), env={ENV_OPT_IN: "1"}
            )
            planned = plan_profile_writes("recon_low_heat", manifest)

            # Verify min write appears immediately before max write for cpu0, cpu4, and GPU.
            pairs = [(w["domain"], w["device"], w["attribute"], w["value"]) for w in planned]
            for cpu in ("cpu0", "cpu4"):
                min_idx = pairs.index(("cpufreq", cpu, "scaling_min_freq", "1401600"))
                max_idx = pairs.index(("cpufreq", cpu, "scaling_max_freq", "1401600"))
                self.assertEqual(max_idx, min_idx + 1)

            gpu_min_idx = pairs.index(
                ("devfreq", "1c00000.qcom,kgsl-3d0", "min_freq", "400000000")
            )
            gpu_max_idx = pairs.index(
                ("devfreq", "1c00000.qcom,kgsl-3d0", "max_freq", "400000000")
            )
            self.assertEqual(gpu_max_idx, gpu_min_idx + 1)

            # Run full session with kernel EINVAL enforcement on min > max / max < min.
            recorded: List[Tuple[str, str]] = []
            snap_path = os.path.join(tmp, "baseline_snapshot.json")
            session = PowerProfileSession(
                profile="recon_low_heat",
                deadman_seconds=5.0,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "profiles.lock"),
                snapshot_path=snap_path,
                log_path=os.path.join(tmp, "profile_session.jsonl"),
                env={ENV_OPT_IN: "1"},
                write_fn=_make_einval_write_fn(recorded),
                install_signals=False,
            )
            res = session.run(duration_seconds=0.08)
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["restore"]["error_count"], 0)
            self.assertFalse(os.path.exists(snap_path))

            # Verify elevated baselines were restored cleanly.
            for cpu in ("cpu0", "cpu4"):
                cdir = sys_root / "devices/system/cpu" / cpu / "cpufreq"
                self.assertEqual(
                    (cdir / "scaling_min_freq").read_text(encoding="utf-8").strip(),
                    "1689600",
                )
                self.assertEqual(
                    (cdir / "scaling_max_freq").read_text(encoding="utf-8").strip(),
                    "2016000",
                )
                self.assertEqual(
                    (cdir / "scaling_governor").read_text(encoding="utf-8").strip(),
                    "interactive",
                )
            gpu_dir = sys_root / "class/devfreq/1c00000.qcom,kgsl-3d0"
            self.assertEqual(
                (gpu_dir / "min_freq").read_text(encoding="utf-8").strip(),
                "510000000",
            )
            self.assertEqual(
                (gpu_dir / "max_freq").read_text(encoding="utf-8").strip(),
                "650000000",
            )
            self.assertEqual(
                (gpu_dir / "governor").read_text(encoding="utf-8").strip(),
                "msm-adreno-tz",
            )

    def test_elevated_readonly_min_freq_clamps_target_max_and_avoids_einval(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_sysfs(
                Path(tmp) / "sys",
                cpu_min_freq="1500000",  # between 1401600 and 1689600 -> clamp to 1689600
                cpu_min_mode=0o444,
                gpu_min_freq="510000000",
                gpu_min_mode=0o444,
            )
            # Set cpu4 read-only min above all listed available_frequencies -> clamp to 2200000.
            _write_node(
                sys_root / "devices/system/cpu/cpu4/cpufreq/scaling_min_freq",
                "2200000\n",
                0o444,
            )
            _write_node(
                sys_root / "devices/system/cpu/cpu4/cpufreq/scaling_max_freq",
                "2200000\n",
                0o644,
            )

            manifest = run_capability_probe(
                sys_root=str(sys_root), env={ENV_OPT_IN: "1"}
            )
            planned = plan_profile_writes("recon_low_heat", manifest)
            planned_map = {
                (w["domain"], w["device"], w["attribute"]): w["value"] for w in planned
            }

            self.assertNotIn(("cpufreq", "cpu0", "scaling_min_freq"), planned_map)
            self.assertNotIn(("cpufreq", "cpu4", "scaling_min_freq"), planned_map)
            self.assertNotIn(
                ("devfreq", "1c00000.qcom,kgsl-3d0", "min_freq"), planned_map
            )
            self.assertEqual(
                planned_map[("cpufreq", "cpu0", "scaling_max_freq")], "1689600"
            )
            self.assertEqual(
                planned_map[("cpufreq", "cpu4", "scaling_max_freq")], "2200000"
            )
            self.assertEqual(
                planned_map[("devfreq", "1c00000.qcom,kgsl-3d0", "max_freq")],
                "510000000",
            )

            recorded: List[Tuple[str, str]] = []
            session = PowerProfileSession(
                profile="recon_low_heat",
                deadman_seconds=5.0,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "profiles.lock"),
                snapshot_path=os.path.join(tmp, "baseline_snapshot.json"),
                log_path=os.path.join(tmp, "profile_session.jsonl"),
                env={ENV_OPT_IN: "1"},
                write_fn=_make_einval_write_fn(recorded),
                install_signals=False,
            )
            res = session.run(duration_seconds=0.08)
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["restore"]["error_count"], 0)
            self.assertEqual(
                (
                    sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_max_freq"
                ).read_text(encoding="utf-8").strip(),
                "2016000",
            )
            self.assertEqual(
                (
                    sys_root / "class/devfreq/1c00000.qcom,kgsl-3d0/max_freq"
                ).read_text(encoding="utf-8").strip(),
                "650000000",
            )

    def test_non_numeric_or_unreadable_min_freq_falls_back_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_sysfs(Path(tmp) / "sys")
            _write_node(
                sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_min_freq",
                "not-a-number\n",
                0o644,
            )
            cpu4_min = sys_root / "devices/system/cpu/cpu4/cpufreq/scaling_min_freq"
            _write_node(cpu4_min, "1689600\n", 0o200)
            _write_node(
                sys_root / "class/devfreq/1c00000.qcom,kgsl-3d0/min_freq",
                "invalid\n",
                0o644,
            )
            try:
                manifest = run_capability_probe(
                    sys_root=str(sys_root), env={ENV_OPT_IN: "1"}
                )
                planned = plan_profile_writes("recon_low_heat", manifest)
                planned_map = {
                    (w["domain"], w["device"], w["attribute"]): w["value"]
                    for w in planned
                }
                self.assertNotIn(("cpufreq", "cpu0", "scaling_min_freq"), planned_map)
                self.assertNotIn(("cpufreq", "cpu4", "scaling_min_freq"), planned_map)
                self.assertNotIn(
                    ("devfreq", "1c00000.qcom,kgsl-3d0", "min_freq"), planned_map
                )
                self.assertEqual(
                    planned_map[("cpufreq", "cpu0", "scaling_max_freq")], "1401600"
                )
                self.assertEqual(
                    planned_map[("cpufreq", "cpu4", "scaling_max_freq")], "1401600"
                )
                self.assertEqual(
                    planned_map[("devfreq", "1c00000.qcom,kgsl-3d0", "max_freq")],
                    "400000000",
                )
            finally:
                os.chmod(cpu4_min, 0o644)

    def test_reused_snapshot_missing_min_freq_drops_dependent_lowered_max_write(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_sysfs(
                Path(tmp) / "sys",
                cpu_min_freq="1689600",
                gpu_min_freq="510000000",
            )
            manifest = run_capability_probe(
                sys_root=str(sys_root), env={ENV_OPT_IN: "1"}
            )
            planned = plan_profile_writes("recon_low_heat", manifest)
            snapshot = capture_baseline_snapshot(manifest)

            # Simulate a reused baseline_snapshot.json that omits cpu0 scaling_min_freq and GPU min_freq.
            del snapshot["cpufreq"]["cpu0"]["scaling_min_freq"]
            del snapshot["devfreq"]["1c00000.qcom,kgsl-3d0"]["min_freq"]

            filtered = _filter_writes_with_snapshot_coverage(planned, snapshot)
            filtered_keys = {
                (w["domain"], w["device"], w["attribute"]) for w in filtered
            }
            self.assertNotIn(("cpufreq", "cpu0", "scaling_min_freq"), filtered_keys)
            self.assertNotIn(("cpufreq", "cpu0", "scaling_max_freq"), filtered_keys)
            self.assertIn(("cpufreq", "cpu0", "scaling_governor"), filtered_keys)
            self.assertIn(("cpufreq", "cpu4", "scaling_min_freq"), filtered_keys)
            self.assertIn(("cpufreq", "cpu4", "scaling_max_freq"), filtered_keys)
            self.assertNotIn(
                ("devfreq", "1c00000.qcom,kgsl-3d0", "min_freq"), filtered_keys
            )
            self.assertNotIn(
                ("devfreq", "1c00000.qcom,kgsl-3d0", "max_freq"), filtered_keys
            )
            self.assertIn(
                ("devfreq", "1c00000.qcom,kgsl-3d0", "governor"), filtered_keys
            )

            # Persist the partial snapshot and run a full session with EINVAL enforcement.
            snap_path = os.path.join(tmp, "baseline_snapshot.json")
            Path(snap_path).write_text(json.dumps(snapshot), encoding="utf-8")

            recorded: List[Tuple[str, str]] = []
            session = PowerProfileSession(
                profile="recon_low_heat",
                deadman_seconds=5.0,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "profiles.lock"),
                snapshot_path=snap_path,
                log_path=os.path.join(tmp, "profile_session.jsonl"),
                env={ENV_OPT_IN: "1"},
                write_fn=_make_einval_write_fn(recorded),
                install_signals=False,
            )
            res = session.run(duration_seconds=0.08)
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["restore"]["error_count"], 0)
            self.assertFalse(os.path.exists(snap_path))

            # Uncovered min attributes were never touched.
            written_paths = {p for p, _ in recorded}
            self.assertNotIn(
                str(sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_min_freq"),
                written_paths,
            )
            self.assertNotIn(
                str(sys_root / "class/devfreq/1c00000.qcom,kgsl-3d0/min_freq"),
                written_paths,
            )
            # Covered cpu4 elevated min and max restored cleanly.
            self.assertEqual(
                (
                    sys_root / "devices/system/cpu/cpu4/cpufreq/scaling_min_freq"
                ).read_text(encoding="utf-8").strip(),
                "1689600",
            )
            self.assertEqual(
                (
                    sys_root / "devices/system/cpu/cpu4/cpufreq/scaling_max_freq"
                ).read_text(encoding="utf-8").strip(),
                "2016000",
            )

    def test_normal_low_min_freq_preserves_existing_write_plan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_sysfs(Path(tmp) / "sys")
            manifest = run_capability_probe(
                sys_root=str(sys_root), env={ENV_OPT_IN: "1"}
            )
            planned = plan_profile_writes("recon_low_heat", manifest)
            attrs = [(w["domain"], w["device"], w["attribute"], w["value"]) for w in planned]
            self.assertEqual(
                attrs,
                [
                    ("cpufreq", "cpu0", "scaling_governor", "powersave"),
                    ("cpufreq", "cpu0", "scaling_max_freq", "1401600"),
                    ("cpufreq", "cpu4", "scaling_governor", "powersave"),
                    ("cpufreq", "cpu4", "scaling_max_freq", "1401600"),
                    ("devfreq", "1c00000.qcom,kgsl-3d0", "governor", "powersave"),
                    ("devfreq", "1c00000.qcom,kgsl-3d0", "max_freq", "400000000"),
                ],
            )


if __name__ == "__main__":
    unittest.main()
