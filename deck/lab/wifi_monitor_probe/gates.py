#!/usr/bin/env python3
"""Graduation gate evaluator for promoting Wi-Fi monitor lab spike into production.

Evaluates recorded on-device artifacts in deck/lab/wifi_monitor_probe/out/ against:
- Gate 1: Real-signal capture — valid PCAP (DLT_IEEE802_11_RADIO) & JSONL with valid
          radiotap headers, >= 1 real AP beacon, and >= 1 real client probe request
          with RSSI between -100 and -15 dBm.
- Gate 2: Rollback reliability — >= 3 consecutive clean con_mode=0 rollback cycles
          within 15 seconds recorded in out/rollback_history.jsonl.
- Gate 3: Memory & disk budget — peak combined production + lab RSS < 350 MB and
          ring artifacts <= 50 MB.
- Gate 4: Uplink policy resolved — either dual-radio USB adapter LIVE_READY (AR9271 /
          ath9k_htc) or an approved scheduled-window uplink policy in out/uplink_policy.json.
- Gate 5: Production integration into deck/rf_collector.py, deck/amap_es56.js, and
          deck/index.html (STRICTLY BLOCKED until Gates 1-4 all PASS).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

try:
    from . import (
        DEFAULT_OUT_DIR,
        MAX_VALID_RSSI_DBM,
        MIN_VALID_RSSI_DBM,
        REQUIRED_CLEAN_ROLLBACK_CYCLES,
        RING_CAP_BYTES,
        ROLLBACK_RECOVERY_DEADLINE_SEC,
        RSS_BUDGET_MB,
        STATE_LIVE_READY,
    )
    from .capture import inspect_pcap_file
except ImportError:  # pragma: no cover - direct script execution on device
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from __init__ import (  # type: ignore
        DEFAULT_OUT_DIR,
        MAX_VALID_RSSI_DBM,
        MIN_VALID_RSSI_DBM,
        REQUIRED_CLEAN_ROLLBACK_CYCLES,
        RING_CAP_BYTES,
        ROLLBACK_RECOVERY_DEADLINE_SEC,
        RSS_BUDGET_MB,
        STATE_LIVE_READY,
    )
    from capture import inspect_pcap_file  # type: ignore


VALID_UPLINK_POLICIES = frozenset({"dual_radio_usb", "scheduled_maintenance_window"})


def _load_json_opt(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _load_jsonl_opt(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    records: List[Dict[str, Any]] = []
    try:
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                records.append(obj)
    except OSError:
        return []
    return records


def evaluate_gate_1(out_dir: Path) -> Dict[str, Any]:
    """Gate 1: Valid radiotap PCAP + JSONL with real beacons and client probe requests."""
    pcap_files = sorted(out_dir.glob("wifi_mon_*.pcap")) if out_dir.is_dir() else []
    jsonl_files = sorted(out_dir.glob("wifi_mon_*.jsonl")) if out_dir.is_dir() else []

    if not pcap_files and not jsonl_files:
        return {
            "gate": 1,
            "name": "real_signal_radiotap_capture",
            "status": "PENDING",
            "reason": f"no captured PCAP or JSONL ring files found in {out_dir}",
            "beacons": 0,
            "valid_probe_requests": 0,
            "pcap_radiotap_packets": 0,
        }

    valid_pcap_headers = 0
    pcap_radiotap_packets = 0
    for pf in pcap_files:
        info = inspect_pcap_file(pf)
        if info["valid_header"]:
            valid_pcap_headers += 1
        pcap_radiotap_packets += int(info["radiotap_valid_count"])

    beacons = 0
    probe_requests_total = 0
    valid_probe_requests = 0
    radiotap_records = 0

    for jf in jsonl_files:
        for rec in _load_jsonl_opt(jf):
            if not rec.get("radiotap_valid"):
                continue
            radiotap_records += 1
            ftype = rec.get("frame_type")
            rssi = rec.get("rssi_dbm")
            rssi_ok = isinstance(rssi, (int, float)) and (
                MIN_VALID_RSSI_DBM <= float(rssi) <= MAX_VALID_RSSI_DBM
            )
            if ftype == "beacon" and rssi_ok:
                beacons += 1
            elif ftype == "probe_req":
                probe_requests_total += 1
                if rssi_ok:
                    valid_probe_requests += 1

    failures: List[str] = []
    if valid_pcap_headers == 0 or pcap_radiotap_packets == 0:
        failures.append(
            f"valid radiotap PCAP packets missing (valid_pcaps={valid_pcap_headers}, packets={pcap_radiotap_packets})"
        )
    if radiotap_records == 0:
        failures.append("zero valid radiotap JSONL records")
    if beacons == 0:
        failures.append("zero real AP beacons with valid RSSI (-100..-15 dBm)")
    if valid_probe_requests == 0:
        failures.append(
            f"zero client probe requests with RSSI in [{MIN_VALID_RSSI_DBM}, {MAX_VALID_RSSI_DBM}] dBm "
            f"(total_probe_req={probe_requests_total})"
        )

    if failures:
        return {
            "gate": 1,
            "name": "real_signal_radiotap_capture",
            "status": "FAIL",
            "reason": "; ".join(failures),
            "beacons": beacons,
            "valid_probe_requests": valid_probe_requests,
            "pcap_radiotap_packets": pcap_radiotap_packets,
        }

    return {
        "gate": 1,
        "name": "real_signal_radiotap_capture",
        "status": "PASS",
        "reason": (
            f"verified radiotap PCAP ({pcap_radiotap_packets} pkts), {beacons} beacon(s), "
            f"and {valid_probe_requests} client probe request(s) with RSSI in "
            f"[{MIN_VALID_RSSI_DBM}, {MAX_VALID_RSSI_DBM}] dBm"
        ),
        "beacons": beacons,
        "valid_probe_requests": valid_probe_requests,
        "pcap_radiotap_packets": pcap_radiotap_packets,
    }


def evaluate_gate_2(out_dir: Path) -> Dict[str, Any]:
    """Gate 2: >= 3 consecutive clean con_mode=0 rollback cycles within 15 seconds."""
    history_path = out_dir / "rollback_history.jsonl"
    records = _load_jsonl_opt(history_path)
    if not records:
        return {
            "gate": 2,
            "name": "three_consecutive_clean_rollbacks",
            "status": "PENDING",
            "reason": f"no rollback history found at {history_path}",
            "consecutive_clean_cycles": 0,
            "total_cycles": 0,
        }

    trailing_streak = 0
    for rec in reversed(records):
        clean = bool(rec.get("clean"))
        con_mode_ok = rec.get("con_mode_after") == 0
        elapsed = float(rec.get("recovery_elapsed_sec") or 0.0)
        within_deadline = elapsed <= ROLLBACK_RECOVERY_DEADLINE_SEC
        if clean and con_mode_ok and within_deadline:
            trailing_streak += 1
        else:
            break

    if trailing_streak >= REQUIRED_CLEAN_ROLLBACK_CYCLES:
        return {
            "gate": 2,
            "name": "three_consecutive_clean_rollbacks",
            "status": "PASS",
            "reason": (
                f"{trailing_streak} consecutive clean con_mode=0 rollback cycles "
                f"(<= {ROLLBACK_RECOVERY_DEADLINE_SEC}s)"
            ),
            "consecutive_clean_cycles": trailing_streak,
            "total_cycles": len(records),
        }

    return {
        "gate": 2,
        "name": "three_consecutive_clean_rollbacks",
        "status": "FAIL",
        "reason": (
            f"trailing clean rollback streak is {trailing_streak} < required "
            f"{REQUIRED_CLEAN_ROLLBACK_CYCLES}"
        ),
        "consecutive_clean_cycles": trailing_streak,
        "total_cycles": len(records),
    }


def evaluate_gate_3(out_dir: Path) -> Dict[str, Any]:
    """Gate 3: Combined production + lab RSS < 350 MB and ring artifacts <= 50 MB."""
    probe_path = out_dir / "latest_probe.json"
    probe = _load_json_opt(probe_path)
    if not probe:
        return {
            "gate": 3,
            "name": "rss_and_disk_budget",
            "status": "PENDING",
            "reason": f"no probe report found at {probe_path}",
            "peak_rss_mb": None,
            "ring_bytes": 0,
        }

    peak_rss = float(probe.get("peak_rss_mb") or 0.0)
    ring_bytes = 0
    if out_dir.is_dir():
        for p in out_dir.iterdir():
            if p.is_file() and p.name.startswith("wifi_mon_") and p.suffix in (".pcap", ".jsonl"):
                try:
                    ring_bytes += p.stat().st_size
                except OSError:
                    pass

    failures: List[str] = []
    if peak_rss >= RSS_BUDGET_MB:
        failures.append(f"peak combined RSS {peak_rss} MB >= {RSS_BUDGET_MB} MB budget")
    if ring_bytes > RING_CAP_BYTES:
        failures.append(f"ring artifacts {ring_bytes} bytes > {RING_CAP_BYTES} byte cap")

    if failures:
        return {
            "gate": 3,
            "name": "rss_and_disk_budget",
            "status": "FAIL",
            "reason": "; ".join(failures),
            "peak_rss_mb": peak_rss,
            "ring_bytes": ring_bytes,
        }

    return {
        "gate": 3,
        "name": "rss_and_disk_budget",
        "status": "PASS",
        "reason": (
            f"peak combined RSS {peak_rss} MB < {RSS_BUDGET_MB} MB and "
            f"ring size {ring_bytes} bytes <= {RING_CAP_BYTES} bytes"
        ),
        "peak_rss_mb": peak_rss,
        "ring_bytes": ring_bytes,
    }


def evaluate_gate_4(out_dir: Path) -> Dict[str, Any]:
    """Gate 4: Resolved dual-radio USB adapter or approved scheduled-window uplink policy."""
    usb_audit = _load_json_opt(out_dir / "latest_usb_audit.json")
    if usb_audit and usb_audit.get("status") == STATE_LIVE_READY:
        return {
            "gate": 4,
            "name": "uplink_policy_resolved",
            "status": "PASS",
            "policy": "dual_radio_usb",
            "reason": "dual-radio USB monitor adapter verified LIVE_READY (wlan0 uplink preserved)",
        }

    policy_path = out_dir / "uplink_policy.json"
    policy_doc = _load_json_opt(policy_path)
    if policy_doc:
        policy = str(policy_doc.get("policy") or "").strip()
        approved = bool(policy_doc.get("approved"))
        if policy in VALID_UPLINK_POLICIES and approved:
            return {
                "gate": 4,
                "name": "uplink_policy_resolved",
                "status": "PASS",
                "policy": policy,
                "reason": f"approved uplink policy recorded: {policy}",
            }
        return {
            "gate": 4,
            "name": "uplink_policy_resolved",
            "status": "FAIL",
            "policy": policy or None,
            "reason": (
                f"uplink_policy.json incomplete (policy={policy!r}, approved={approved}); "
                "must approve dual_radio_usb or scheduled_maintenance_window"
            ),
        }

    return {
        "gate": 4,
        "name": "uplink_policy_resolved",
        "status": "PENDING",
        "policy": None,
        "reason": (
            "uplink policy unresolved: neither LIVE_READY dual-radio USB adapter nor "
            f"approved {policy_path.name} present"
        ),
    }


def evaluate_all_gates(out_dir: Path = DEFAULT_OUT_DIR) -> Dict[str, Any]:
    """Evaluate all Wi-Fi monitor lab graduation gates (Gates 1-5)."""
    out_path = Path(out_dir)
    g1 = evaluate_gate_1(out_path)
    g2 = evaluate_gate_2(out_path)
    g3 = evaluate_gate_3(out_path)
    g4 = evaluate_gate_4(out_path)
    ready = all(g["status"] == "PASS" for g in (g1, g2, g3, g4))
    g5 = {
        "gate": 5,
        "name": "production_integration",
        "status": "READY" if ready else "BLOCKED",
        "reason": (
            "Gates 1-4 passed; eligible for production promotion into deck/rf_collector.py, "
            "deck/amap_es56.js, and deck/index.html"
            if ready
            else "blocked until Gates 1, 2, 3, and 4 all PASS"
        ),
        "targets": [
            "deck/rf_collector.py",
            "deck/amap_es56.js",
            "deck/index.html",
        ],
    }
    return {
        "out_dir": str(out_path),
        "graduation_ready": ready,
        "gates": [g1, g2, g3, g4, g5],
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(
        description="Evaluate Wi-Fi monitor lab graduation gates (Gates 1-5)."
    )
    p.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Lab output directory to inspect.",
    )
    p.add_argument("--json", action="store_true", help="Emit JSON report.")
    args = p.parse_args(argv)

    result = evaluate_all_gates(args.out_dir)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"[WIFI-MON GATES] graduation_ready={result['graduation_ready']}")
        for g in result["gates"]:
            print(f"  Gate {g['gate']} ({g['name']}): {g['status']} — {g['reason']}")
    return 0 if result["graduation_ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
