#!/usr/bin/env python3
"""Graduation gate evaluator for promoting RTL-SDR lab spike into production.

Evaluates recorded on-device artifacts in deck/lab/rtl_sdr/out/ against:
- Gate 1: rtl_test sustains >= 60s with acceptable sample loss & zero USB brownouts
- Gate 2: Live 433 MHz ISM or 1090 MHz ADS-B decode succeeds offline (>= 1 real frame)
- Gate 3: 20-minute soak test keeps total pipeline RSS < 350 MB with zero OOM events
- Gate 4: Production integration into deck/rf_collector.py, deck/index.html,
          and optional deck/amap_es56.js (BLOCKED until Gates 1-3 all PASS)
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

try:
    from . import DEFAULT_OUT_DIR, RSS_BUDGET_MB
except ImportError:  # pragma: no cover - direct script execution inside chroot
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from __init__ import DEFAULT_OUT_DIR, RSS_BUDGET_MB  # type: ignore


MIN_PROBE_DURATION_SEC = 60.0
MIN_SOAK_DURATION_SEC = 20 * 60.0  # 1200 seconds


def _load_json_opt(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def evaluate_gate_1(out_dir: Path) -> Dict[str, Any]:
    """Gate 1: rtl_test sustains >= 60s with acceptable sample loss & zero brownouts."""
    probe_path = out_dir / "latest_probe.json"
    probe = _load_json_opt(probe_path)
    if not probe:
        return {
            "gate": 1,
            "name": "rtl_test_60s_stability",
            "status": "PENDING",
            "reason": f"no probe report found at {probe_path}",
        }

    checks = probe.get("checks") or {}
    rtl = checks.get("rtl_test") or {}
    vbus = checks.get("otg_vbus") or {}
    perm = checks.get("dev_bus_usb_permissions") or {}
    elapsed = float(rtl.get("elapsed_sec") or 0.0)
    usb_reset = bool(vbus.get("usb_reset_detected"))

    if probe.get("overall_status") == "STANDBY":
        return {
            "gate": 1,
            "name": "rtl_test_60s_stability",
            "status": "PENDING",
            "reason": "latest probe ran in STANDBY (no RTL2832U dongle attached)",
        }

    failures: List[str] = []
    if perm.get("status") != "PASS":
        failures.append(f"/dev/bus/usb permissions: {perm.get('status')}")
    if rtl.get("status") != "PASS":
        failures.append(f"rtl_test status={rtl.get('status')} ({rtl.get('reason')})")
    if elapsed < MIN_PROBE_DURATION_SEC:
        failures.append(f"rtl_test elapsed {elapsed}s < required {MIN_PROBE_DURATION_SEC}s")
    if usb_reset or vbus.get("status") != "PASS":
        failures.append(f"OTG VBUS check status={vbus.get('status')} usb_reset={usb_reset}")

    if failures:
        return {
            "gate": 1,
            "name": "rtl_test_60s_stability",
            "status": "FAIL",
            "reason": "; ".join(failures),
            "power_mode": probe.get("power_mode"),
            "elapsed_sec": elapsed,
        }

    return {
        "gate": 1,
        "name": "rtl_test_60s_stability",
        "status": "PASS",
        "reason": f"rtl_test sustained {elapsed}s with zero USB brownouts ({probe.get('power_mode')})",
        "power_mode": probe.get("power_mode"),
        "elapsed_sec": elapsed,
        "tuner": (rtl.get("metrics") or {}).get("tuner"),
        "ppm_offset": (rtl.get("metrics") or {}).get("ppm_offset"),
    }


def evaluate_gate_2(out_dir: Path) -> Dict[str, Any]:
    """Gate 2: >= 1 authentic decoded 433 MHz ISM or 1090 MHz ADS-B frame logged offline."""
    capture_files = sorted(out_dir.glob("capture_*.jsonl"))
    if not capture_files:
        return {
            "gate": 2,
            "name": "real_signal_offline_decode",
            "status": "PENDING",
            "reason": f"no capture JSONL files found in {out_dir}",
            "valid_frames": 0,
        }

    valid_ism = 0
    valid_adsb = 0
    checked_files: List[str] = []
    for cf in capture_files:
        checked_files.append(cf.name)
        try:
            for raw_line in cf.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue
                if rec.get("mode") == "ism433" and rec.get("source") == "rtl_433" and isinstance(rec.get("frame"), dict):
                    valid_ism += 1
                elif rec.get("mode") == "adsb1090" and rec.get("source") == "dump1090" and rec.get("raw_hex"):
                    valid_adsb += 1
        except OSError:
            continue

    total = valid_ism + valid_adsb
    if total > 0:
        return {
            "gate": 2,
            "name": "real_signal_offline_decode",
            "status": "PASS",
            "reason": f"verified {total} authentic offline frame(s) (ism433={valid_ism}, adsb1090={valid_adsb})",
            "valid_frames": total,
            "ism433_frames": valid_ism,
            "adsb1090_frames": valid_adsb,
            "files_checked": checked_files,
        }

    return {
        "gate": 2,
        "name": "real_signal_offline_decode",
        "status": "FAIL",
        "reason": "capture files exist but contain zero valid ISM433 or ADS-B frames",
        "valid_frames": 0,
        "files_checked": checked_files,
    }


def evaluate_gate_3(out_dir: Path) -> Dict[str, Any]:
    """Gate 3: 20-minute soak keeps total pipeline RSS < 350 MB with zero OOM events."""
    soak_path = out_dir / "latest_soak.json"
    soak = _load_json_opt(soak_path)
    if not soak:
        return {
            "gate": 3,
            "name": "soak_20m_rss_under_350mb",
            "status": "PENDING",
            "reason": f"no soak report found at {soak_path}",
        }

    peak = float(soak.get("peak_total_rss_mb") or 0.0)
    oom_events = soak.get("new_oom_events") or []
    duration = max(
        float(soak.get("duration_nominal_sec") or 0.0),
        float(soak.get("elapsed_sec") or 0.0),
    )

    failures: List[str] = []
    if soak.get("status") != "PASS":
        failures.append(f"soak status={soak.get('status')}")
    if duration < MIN_SOAK_DURATION_SEC:
        failures.append(f"soak duration {duration}s < required {MIN_SOAK_DURATION_SEC}s (20 min)")
    if peak >= RSS_BUDGET_MB:
        failures.append(f"peak total RSS {peak} MB >= {RSS_BUDGET_MB} MB budget")
    if oom_events:
        failures.append(f"{len(oom_events)} OOM event(s) detected")

    if failures:
        return {
            "gate": 3,
            "name": "soak_20m_rss_under_350mb",
            "status": "FAIL",
            "reason": "; ".join(failures),
            "peak_total_rss_mb": peak,
            "duration_sec": duration,
        }

    return {
        "gate": 3,
        "name": "soak_20m_rss_under_350mb",
        "status": "PASS",
        "reason": f"soak passed ({duration}s, peak RSS {peak} MB < {RSS_BUDGET_MB} MB, 0 OOM)",
        "peak_total_rss_mb": peak,
        "duration_sec": duration,
    }


def evaluate_all_gates(out_dir: Path = DEFAULT_OUT_DIR) -> Dict[str, Any]:
    g1 = evaluate_gate_1(out_dir)
    g2 = evaluate_gate_2(out_dir)
    g3 = evaluate_gate_3(out_dir)
    ready = all(g["status"] == "PASS" for g in (g1, g2, g3))
    g4 = {
        "gate": 4,
        "name": "production_integration",
        "status": "READY" if ready else "BLOCKED",
        "reason": (
            "Gates 1-3 passed; eligible for production promotion into deck/rf_collector.py, "
            "deck/index.html, and optional deck/amap_es56.js"
            if ready
            else "blocked until Gates 1, 2, and 3 all PASS"
        ),
        "targets": [
            "deck/rf_collector.py:L204",
            "deck/index.html:L906",
            "deck/index.html:L1026",
            "deck/index.html:L1993",
            "deck/amap_es56.js (optional ADS-B tracks)",
        ],
    }
    return {
        "out_dir": str(out_dir),
        "graduation_ready": ready,
        "gates": [g1, g2, g3, g4],
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Evaluate RTL-SDR lab graduation gates (Gates 1-4).")
    p.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="Lab output directory to inspect.")
    p.add_argument("--json", action="store_true", help="Emit JSON report.")
    args = p.parse_args(argv)

    result = evaluate_all_gates(args.out_dir)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"[RTL-LAB GATES] graduation_ready={result['graduation_ready']}")
        for g in result["gates"]:
            print(f"  Gate {g['gate']} ({g['name']}): {g['status']} — {g['reason']}")
    return 0 if result["graduation_ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
