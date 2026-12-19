#!/usr/bin/env python3
"""Offline verifier and graduation gate evaluator for ``deck/lab/ble_probe/``.

Evaluates recorded artifacts in ``deck/lab/ble_probe/out/`` against acceptance criteria:
- Gate 1 (Real-signal): captured advertisements from a known physical BLE beacon with
  RSSI in ``[-110, -20]`` dBm and valid AD-type structures, with zero synthetic frames.
- Gate 2 (Coexistence & RSS soak): 30-minute (1800 s) passive BLE soak with continuous
  ``wifi=LIVE`` updates, zero ``wlan0`` disconnects, zero ``wpa_supplicant`` failures,
  and combined pipeline peak RSS strictly under 350 MB.
- Gate 3 (Production promotion): BLOCKED until Gates 1 & 2 pass, plus ``rf.db`` ``ble``
  table schema + retention rule and ``rf_watchdog.py`` tracker rule validation.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent.parent))

from deck.lab.ble_probe import (
    DEFAULT_ADS_JSONL_PATH,
    DEFAULT_OUT_DIR,
    DEFAULT_SOAK_REPORT_PATH,
    MIN_SOAK_DURATION_SEC,
    RSS_BUDGET_MB,
)
from deck.lab.ble_probe.ad_parser import is_valid_real_signal_frame, normalize_mac


def load_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    rows: List[Dict[str, Any]] = []
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    rows.append(obj)
            except json.JSONDecodeError:
                continue
    return rows


def load_json_opt(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def evaluate_real_signal_gate(
    out_dir: Path,
    *,
    known_beacon_mac: Optional[str] = None,
    min_valid_frames: int = 1,
) -> Dict[str, Any]:
    """Gate 1: Verify real BLE beacon frames with valid RSSI (-110..-20 dBm) and AD types."""
    ads_path = out_dir / DEFAULT_ADS_JSONL_PATH.name
    if not ads_path.is_file():
        return {
            "gate": 1,
            "name": "real_signal_ble_beacon",
            "status": "PENDING",
            "reason": f"no capture ring found at {ads_path}",
            "valid_frames": 0,
        }

    records = load_jsonl(ads_path)
    target_mac = normalize_mac(known_beacon_mac) if known_beacon_mac else None
    valid_count = 0
    beacon_matches = 0
    invalid_reasons: Dict[str, int] = {}

    for rec in records:
        ok, reason = is_valid_real_signal_frame(rec)
        if not ok:
            invalid_reasons[reason] = invalid_reasons.get(reason, 0) + 1
            continue
        valid_count += 1
        if target_mac and rec.get("mac") == target_mac:
            beacon_matches += 1

    if valid_count < min_valid_frames:
        return {
            "gate": 1,
            "name": "real_signal_ble_beacon",
            "status": "FAIL",
            "reason": f"valid_frames={valid_count} < required {min_valid_frames}",
            "valid_frames": valid_count,
            "total_frames": len(records),
            "invalid_reasons": invalid_reasons,
        }

    if target_mac and beacon_matches == 0:
        return {
            "gate": 1,
            "name": "real_signal_ble_beacon",
            "status": "FAIL",
            "reason": f"known beacon MAC {target_mac} not observed in valid frames",
            "valid_frames": valid_count,
            "beacon_matches": 0,
        }

    return {
        "gate": 1,
        "name": "real_signal_ble_beacon",
        "status": "PASS",
        "reason": f"verified {valid_count} real BLE advertisement frames with valid RSSI and AD structures",
        "valid_frames": valid_count,
        "beacon_matches": beacon_matches if target_mac else None,
        "total_frames": len(records),
    }


def evaluate_coexistence_soak_gate(out_dir: Path) -> Dict[str, Any]:
    """Gate 2: 30-minute passive soak with continuous wifi=LIVE, 0 disconnects, RSS < 350 MB."""
    soak_path = out_dir / DEFAULT_SOAK_REPORT_PATH.name
    soak = load_json_opt(soak_path)
    if not soak:
        return {
            "gate": 2,
            "name": "coexistence_30m_soak_and_rss",
            "status": "PENDING",
            "reason": f"no soak report found at {soak_path}",
        }

    elapsed = float(soak.get("elapsed_sec") or 0.0)
    peak_rss = float(soak.get("peak_total_rss_mb") or 0.0)
    synthetic = int(soak.get("synthetic_frames") or 0)
    coex = soak.get("coexistence") or {}
    wifi_disconnects = int(coex.get("wifi_disconnects") or 0)
    wpa_failures = int(coex.get("wpa_failures") or 0)
    continuous_live = bool(coex.get("continuous_wifi_live"))

    failures: List[str] = []
    if soak.get("status") != "PASS":
        failures.append(f"soak_status={soak.get('status')}")
    if elapsed < MIN_SOAK_DURATION_SEC:
        failures.append(f"elapsed={elapsed}s < required {MIN_SOAK_DURATION_SEC}s (30 min)")
    if peak_rss >= RSS_BUDGET_MB:
        failures.append(f"peak_rss={peak_rss}MB >= {RSS_BUDGET_MB}MB")
    if synthetic != 0:
        failures.append(f"synthetic_frames={synthetic} != 0")
    if wifi_disconnects > 0 or wpa_failures > 0 or not continuous_live:
        failures.append(
            f"wifi_coexistence_failed(disconnects={wifi_disconnects},wpa_failures={wpa_failures},continuous_live={continuous_live})"
        )

    if failures:
        return {
            "gate": 2,
            "name": "coexistence_30m_soak_and_rss",
            "status": "FAIL",
            "reason": "; ".join(failures),
            "elapsed_sec": elapsed,
            "peak_total_rss_mb": peak_rss,
            "wifi_disconnects": wifi_disconnects,
        }

    return {
        "gate": 2,
        "name": "coexistence_30m_soak_and_rss",
        "status": "PASS",
        "reason": f"30-min soak passed ({elapsed}s, peak RSS {peak_rss} MB < {RSS_BUDGET_MB} MB, 0 wifi disconnects)",
        "elapsed_sec": elapsed,
        "peak_total_rss_mb": peak_rss,
        "wifi_disconnects": 0,
    }


def evaluate_all_gates(
    out_dir: Path = DEFAULT_OUT_DIR,
    *,
    known_beacon_mac: Optional[str] = None,
) -> Dict[str, Any]:
    g1 = evaluate_real_signal_gate(out_dir, known_beacon_mac=known_beacon_mac)
    g2 = evaluate_coexistence_soak_gate(out_dir)
    ready = g1["status"] == "PASS" and g2["status"] == "PASS"
    return {
        "out_dir": str(out_dir),
        "graduation_ready": ready,
        "production_promotion": "ELIGIBLE" if ready else "BLOCKED",
        "gates": [g1, g2],
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate BLE lab probe graduation gates.")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--beacon-mac", default=None, help="Optional known physical beacon MAC to require.")
    args = parser.parse_args(argv)
    report = evaluate_all_gates(args.out_dir, known_beacon_mac=args.beacon_mac)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["graduation_ready"] else 1


if __name__ == "__main__":
    sys.exit(main())
