#!/usr/bin/env python3
"""Graduation gate evaluator for host-side power_profile daemons.

Validates host-generated shared artifacts under ``/data/local/lab/power_profile/``
strictly read-only from inside the chroot — NEVER requires ``/sys`` mounts
inside the chroot.

Gates:
  - Gate 1 (``host_probe_hardware_assumptions``): Validates host-generated
    ``capability_manifest.json`` against all three TB-X704V hardware assumptions
    in ``deck/lab/power_profile/README.md``:
      1. Writable PMIC charging control (``charging_enabled``, ``input_suspend``,
         or ``constant_charge_current_max``).
      2. Writable ``devfreq`` controls under ``/sys/class/devfreq/*``.
      3. Host ``/sys`` visibility verified (``sysfs.available == True``) so
         chroot ``/sys`` isolation is preserved.
  - Gate 2 (``shared_state_contract``): Validates host-generated ``guard.state``,
    ``guard_status.json``, and (when present) ``profile_status.json`` under the
    shared directory contract.
  - Gate 3 (``soak_stability``): Evaluates ``latest_soak.json`` via
    ``deck.lab.gates.evaluate_soak_gate`` (duration, RSS < 350 MB, 0 OOM,
    0 production restarts).
  - Gate 4 (``production_promotion``): READY only when Gates 1–3 all PASS.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Union

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.gates import (
    DEFAULT_MIN_SOAK_DURATION_SEC,
    as_non_negative_int,
    as_positive_int,
    assemble_gate_report,
    evaluate_soak_gate,
    is_strict_true,
    run_gates_cli,
)
from deck.lab.power_profile import (
    DEFAULT_OUT_DIR,
    PMIC_CONTROL_ATTRS,
    PROFILES,
    RSS_BUDGET_MB,
    STATUS_OK,
    STATUS_STANDBY,
    VERIFY_WRITABLE,
)
from deck.lab.power_profile.state_contract import (
    GUARD_STATE_FILENAME,
    GUARD_STATUS_FILENAME,
    MANIFEST_FILENAME,
    PROFILE_STATUS_FILENAME,
    SOAK_REPORT_FILENAME,
    VALID_GUARD_STATE_TOKENS,
    read_guard_state,
    read_guard_status,
    read_probe_manifest,
    read_profile_status,
)
from deck.lab.runtime import JSON_LOAD_MISSING, JSON_LOAD_OK

MIN_SOAK_DURATION_SEC = DEFAULT_MIN_SOAK_DURATION_SEC


def _validate_pmic_assumption(manifest: Mapping[str, Any]) -> Dict[str, Any]:
    """Validate Assumption 1: at least one verified writable PMIC charging control."""
    ps = manifest.get("power_supply")
    if not isinstance(ps, Mapping):
        return {
            "passed": False,
            "reason": "manifest missing 'power_supply' object",
            "writable_controls": [],
        }

    raw_list = ps.get("writable_pmic_controls")
    pmic_controls = ps.get("pmic_controls")
    if not isinstance(raw_list, list):
        return {
            "passed": False,
            "reason": "manifest power_supply.writable_pmic_controls missing or not a list",
            "writable_controls": [],
        }

    verified_keys: List[str] = []
    for item in raw_list:
        if not isinstance(item, Mapping):
            continue
        key = item.get("key")
        attr = item.get("attribute")
        if not isinstance(key, str) or attr not in PMIC_CONTROL_ATTRS:
            continue
        if isinstance(pmic_controls, Mapping) and key in pmic_controls:
            node = pmic_controls[key]
            if not (
                isinstance(node, Mapping)
                and is_strict_true(node.get("exists"))
                and is_strict_true(node.get("write_eligible"))
                and node.get("verification_status") == VERIFY_WRITABLE
            ):
                continue
        verified_keys.append(key)

    if not verified_keys:
        return {
            "passed": False,
            "reason": (
                "no verified writable PMIC control found "
                "(expected charging_enabled, input_suspend, or constant_charge_current_max)"
            ),
            "writable_controls": [],
        }

    return {
        "passed": True,
        "reason": f"verified {len(verified_keys)} writable PMIC control(s): {', '.join(verified_keys)}",
        "writable_controls": verified_keys,
    }


def _validate_devfreq_assumption(manifest: Mapping[str, Any]) -> Dict[str, Any]:
    """Validate Assumption 2: verified writable devfreq controls under /sys/class/devfreq/*."""
    df = manifest.get("devfreq")
    if not isinstance(df, Mapping):
        return {
            "passed": False,
            "reason": "manifest missing 'devfreq' object",
            "device_count": 0,
            "writable_control_count": 0,
        }

    present = is_strict_true(df.get("present"))
    dev_count = as_non_negative_int(df.get("device_count"))
    raw_writable = df.get("writable_controls")
    if not present or dev_count is None or dev_count <= 0:
        return {
            "passed": False,
            "reason": (
                f"devfreq devices not verified (present={df.get('present')!r}, "
                f"device_count={df.get('device_count')!r})"
            ),
            "device_count": dev_count or 0,
            "writable_control_count": 0,
        }
    if not isinstance(raw_writable, list):
        return {
            "passed": False,
            "reason": "devfreq.writable_controls missing or not a list",
            "device_count": dev_count,
            "writable_control_count": 0,
        }

    devices = df.get("devices")
    verified_controls: List[str] = []
    for item in raw_writable:
        if not isinstance(item, Mapping):
            continue
        dev = item.get("device")
        attr = item.get("attribute")
        if not isinstance(dev, str) or not isinstance(attr, str):
            continue
        if isinstance(devices, Mapping) and dev in devices:
            dev_obj = devices[dev]
            attrs = dev_obj.get("attributes") if isinstance(dev_obj, Mapping) else None
            node = attrs.get(attr) if isinstance(attrs, Mapping) else None
            if isinstance(node, Mapping) and not (
                is_strict_true(node.get("exists"))
                and is_strict_true(node.get("write_eligible"))
                and node.get("verification_status") == VERIFY_WRITABLE
            ):
                continue
        verified_controls.append(f"{dev}/{attr}")

    if not verified_controls:
        return {
            "passed": False,
            "reason": "no verified writable devfreq controls found under /sys/class/devfreq/*",
            "device_count": dev_count,
            "writable_control_count": 0,
        }

    return {
        "passed": True,
        "reason": (
            f"verified {dev_count} devfreq device(s) with "
            f"{len(verified_controls)} writable control(s)"
        ),
        "device_count": dev_count,
        "writable_control_count": len(verified_controls),
    }


def _validate_host_sysfs_assumption(manifest: Mapping[str, Any]) -> Dict[str, Any]:
    """Validate Assumption 3: host-side /sys probe succeeded without chroot /sys mount."""
    sysfs = manifest.get("sysfs")
    if not isinstance(sysfs, Mapping):
        return {
            "passed": False,
            "reason": "manifest missing 'sysfs' object",
            "sys_root": None,
        }

    available = is_strict_true(sysfs.get("available"))
    exists = is_strict_true(sysfs.get("exists"))
    populated = is_strict_true(sysfs.get("populated"))
    sys_root = sysfs.get("sys_root")
    if not (available and exists and populated):
        return {
            "passed": False,
            "reason": (
                f"host sysfs probe unavailable (available={sysfs.get('available')!r}, "
                f"reason={sysfs.get('reason')!r})"
            ),
            "sys_root": sys_root if isinstance(sys_root, str) else None,
        }
    if not isinstance(sys_root, str) or not sys_root:
        return {
            "passed": False,
            "reason": "manifest sysfs.sys_root missing or invalid",
            "sys_root": None,
        }

    return {
        "passed": True,
        "reason": f"host sysfs verified at {sys_root} (chroot /sys mount not required)",
        "sys_root": sys_root,
    }


def evaluate_gate_1(out_dir: Union[str, Path]) -> Dict[str, Any]:
    """Gate 1: Validate host-generated probe manifest against the 3 hardware assumptions."""
    out_path = Path(out_dir)
    status, manifest, err = read_probe_manifest(out_path)
    manifest_path = out_path / MANIFEST_FILENAME

    if status == JSON_LOAD_MISSING:
        return {
            "gate": 1,
            "name": "host_probe_hardware_assumptions",
            "status": "PENDING",
            "reason": f"no host capability manifest found at {manifest_path}",
        }
    if status != JSON_LOAD_OK or manifest is None:
        return {
            "gate": 1,
            "name": "host_probe_hardware_assumptions",
            "status": "FAIL",
            "reason": err or f"invalid capability manifest at {manifest_path}",
        }

    failures: List[str] = []
    if manifest.get("status") != STATUS_OK:
        failures.append(
            f"probe manifest status={manifest.get('status')!r} "
            f"(reason={manifest.get('reason')!r})"
        )

    pmic_res = _validate_pmic_assumption(manifest)
    devfreq_res = _validate_devfreq_assumption(manifest)
    sysfs_res = _validate_host_sysfs_assumption(manifest)

    for label, res in (
        ("pmic_controls", pmic_res),
        ("devfreq_controls", devfreq_res),
        ("host_sysfs_visibility", sysfs_res),
    ):
        if not res["passed"]:
            failures.append(f"{label}: {res['reason']}")

    assumptions = {
        "pmic_controls": pmic_res,
        "devfreq_controls": devfreq_res,
        "host_sysfs_visibility": sysfs_res,
    }

    if failures:
        return {
            "gate": 1,
            "name": "host_probe_hardware_assumptions",
            "status": "FAIL",
            "reason": "; ".join(failures),
            "assumptions": assumptions,
        }

    return {
        "gate": 1,
        "name": "host_probe_hardware_assumptions",
        "status": "PASS",
        "reason": (
            "all 3 hardware assumptions verified via host probe manifest "
            f"(pmic={len(pmic_res['writable_controls'])}, "
            f"devfreq={devfreq_res['writable_control_count']}, "
            f"sys_root={sysfs_res['sys_root']})"
        ),
        "assumptions": assumptions,
    }


def evaluate_gate_2(out_dir: Union[str, Path]) -> Dict[str, Any]:
    """Gate 2: Validate shared host state contract (guard.state, guard_status.json, profile_status.json)."""
    out_path = Path(out_dir)
    gs_status, guard_state, gs_err = read_guard_state(out_path)
    gj_status, guard_status, gj_err = read_guard_status(out_path)
    p_status, profile_status, p_err = read_profile_status(out_path)

    if gs_status == JSON_LOAD_MISSING and gj_status == JSON_LOAD_MISSING:
        return {
            "gate": 2,
            "name": "shared_state_contract",
            "status": "PENDING",
            "reason": (
                f"no shared guard state artifacts found at "
                f"{out_path / GUARD_STATE_FILENAME}"
            ),
        }

    failures: List[str] = []
    if gs_status == JSON_LOAD_MISSING:
        failures.append(f"missing {out_path / GUARD_STATE_FILENAME}")
    elif gs_status != JSON_LOAD_OK or guard_state is None:
        failures.append(gs_err or f"invalid {GUARD_STATE_FILENAME}")

    if gj_status == JSON_LOAD_MISSING:
        failures.append(f"missing {out_path / GUARD_STATUS_FILENAME}")
    elif gj_status != JSON_LOAD_OK or guard_status is None:
        failures.append(gj_err or f"invalid {GUARD_STATUS_FILENAME}")
    else:
        g_stat = guard_status.get("status")
        g_mode = guard_status.get("mode")
        if g_stat != STATUS_OK:
            failures.append(
                f"guard_status.json status={g_stat!r} (expected {STATUS_OK!r})"
            )
        if g_mode not in VALID_GUARD_STATE_TOKENS:
            failures.append(f"guard_status.json invalid mode={g_mode!r}")
        if (
            guard_state is not None
            and isinstance(g_mode, str)
            and guard_state["token"] != g_mode
        ):
            failures.append(
                f"guard.state token ({guard_state['token']!r}) != "
                f"guard_status.json mode ({g_mode!r})"
            )
        pmic_ctrl = guard_status.get("pmic_control")
        if not isinstance(pmic_ctrl, str) or not pmic_ctrl:
            failures.append("guard_status.json missing verified pmic_control")
        cap = as_non_negative_int(guard_status.get("capacity_pct"))
        if cap is None or cap > 100:
            failures.append(
                f"guard_status.json invalid capacity_pct={guard_status.get('capacity_pct')!r}"
            )

    if p_status != JSON_LOAD_MISSING:
        if p_status != JSON_LOAD_OK or profile_status is None:
            failures.append(p_err or f"invalid {PROFILE_STATUS_FILENAME}")
        else:
            p_stat = profile_status.get("status")
            if p_stat not in (STATUS_OK, STATUS_STANDBY):
                failures.append(f"profile_status.json invalid status={p_stat!r}")
            active = profile_status.get("active_profile")
            if active is not None and active not in PROFILES:
                failures.append(
                    f"profile_status.json invalid active_profile={active!r}"
                )
            pid_val = as_positive_int(profile_status.get("pid"))
            if pid_val is None:
                failures.append(
                    f"profile_status.json invalid pid={profile_status.get('pid')!r}"
                )

    if failures:
        return {
            "gate": 2,
            "name": "shared_state_contract",
            "status": "FAIL",
            "reason": "; ".join(failures),
            "guard_state": guard_state,
            "guard_status_present": gj_status == JSON_LOAD_OK,
            "profile_status_present": p_status == JSON_LOAD_OK,
        }

    return {
        "gate": 2,
        "name": "shared_state_contract",
        "status": "PASS",
        "reason": (
            f"shared state contract valid (guard_mode={guard_state['token']}, "
            f"capacity={guard_state['capacity_pct']}%, "
            f"pmic={guard_status['pmic_control']})"
        ),
        "guard_state": guard_state,
        "guard_status_present": True,
        "profile_status_present": p_status == JSON_LOAD_OK,
    }


def evaluate_gate_3(out_dir: Union[str, Path]) -> Dict[str, Any]:
    """Gate 3: Soak test keeps combined RSS < 350 MB with 0 OOM and 0 production restarts."""
    return evaluate_soak_gate(
        out_dir,
        gate_number=3,
        gate_name="soak_stability_rss_under_350mb",
        soak_filename=SOAK_REPORT_FILENAME,
        min_duration_sec=MIN_SOAK_DURATION_SEC,
        rss_budget_mb=RSS_BUDGET_MB,
        use_nominal_duration=False,
        require_positive_rss=True,
        max_production_restarts=0,
    )


def evaluate_hardware_assumptions(
    out_dir: Union[str, Path] = Path(DEFAULT_OUT_DIR),
) -> Dict[str, Any]:
    """Evaluate Gates 1 and 2 (host probe hardware assumptions + shared state contract)."""
    out_path = Path(out_dir)
    g1 = evaluate_gate_1(out_path)
    g2 = evaluate_gate_2(out_path)
    passed = g1["status"] == "PASS" and g2["status"] == "PASS"
    return {
        "out_dir": str(out_path),
        "graduation_ready": passed,
        "hardware_assumptions_verified": passed,
        "gates": [g1, g2],
    }


def evaluate_all_gates(
    out_dir: Union[str, Path] = Path(DEFAULT_OUT_DIR),
) -> Dict[str, Any]:
    """Evaluate Gates 1–4 for power_profile host daemon graduation."""
    out_path = Path(out_dir)
    g1 = evaluate_gate_1(out_path)
    g2 = evaluate_gate_2(out_path)
    g3 = evaluate_gate_3(out_path)
    return assemble_gate_report(
        out_path,
        [g1, g2, g3],
        gate4_name="production_promotion",
        ready_reason=(
            "Gates 1-3 passed; host-side power daemon and shared state contract "
            "verified on TB-X704V without chroot /sys write exposure"
        ),
        targets=[
            "boot/98-power-daemon.sh (Android host Magisk service.d launcher)",
            "/data/local/lab/power_profile/ (read-only shared state contract)",
            "deck/deck_server.py (read-only shared guard.state consumer)",
        ],
    )


def _add_power_cli_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--assumptions-only",
        action="store_true",
        help=(
            "Validate only Gate 1 (3 hardware assumptions) and Gate 2 "
            "(shared state contract), skipping Gate 3 soak."
        ),
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    return run_gates_cli(
        description=(
            "Evaluate power_profile host-side hardware assumptions and "
            "graduation gates from shared artifacts (no chroot /sys required)."
        ),
        banner="POWER-PROFILE GATES",
        default_out_dir=Path(DEFAULT_OUT_DIR),
        evaluate_fn=lambda args: (
            evaluate_hardware_assumptions(args.out_dir)
            if args.assumptions_only
            else evaluate_all_gates(args.out_dir)
        ),
        extra_args_fn=_add_power_cli_args,
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
