#!/usr/bin/env python3
"""Graduation gate evaluator for promoting ultrasonic_modem into production.

Evaluates recorded on-device artifacts under ``/data/local/lab/ultrasonic_modem/``
against:
- Gate 1: Stage 1 HF characterization sweep (16-22 kHz @ 500 Hz) verifies >= 2
          usable 500 Hz-spaced carriers in 18.5-21.5 kHz exceeding 10 dB SNR.
- Gate 2: Stage 2 half-duplex FSK modem decodes >= 1 authentic CRC-16 verified
          packet offline (recorded in ``ultrasonic_modem.jsonl``).
- Gate 3: 20-minute soak keeps combined pipeline RSS < 350 MB with zero OOM
          events (recorded in ``latest_soak.json``).
- Gate 4: Production promotion into ``deck/talk_ptt.py``, ``deck/rf_collector.py``,
          and ``deck/index.html`` (BLOCKED until Gates 1-3 all PASS).
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.gates import (
    DEFAULT_MIN_SOAK_DURATION_SEC,
    DEFAULT_RSS_BUDGET_MB,
    assemble_gate_report,
    evaluate_soak_gate,
    run_gates_cli,
)
from deck.lab.runtime import load_json_opt, load_jsonl
from deck.lab.ultrasonic_modem import (
    DEFAULT_EVENTS_JSONL_PATH,
    DEFAULT_OUT_DIR,
    DEFAULT_SWEEP_REPORT_PATH,
    STANDBY,
    STANDBY_ALSA_BUSY,
    STANDBY_LOCK_CONTENDED,
    STANDBY_NO_BINARY,
    STANDBY_OPT_IN_REQUIRED,
)

MIN_USABLE_CARRIERS = 2
MIN_SOAK_DURATION_SEC = DEFAULT_MIN_SOAK_DURATION_SEC
RSS_BUDGET_MB = DEFAULT_RSS_BUDGET_MB

_PENDING_SWEEP_STATUSES = frozenset(
    {
        STANDBY,
        STANDBY_OPT_IN_REQUIRED,
        STANDBY_NO_BINARY,
        STANDBY_ALSA_BUSY,
        STANDBY_LOCK_CONTENDED,
    }
)


def evaluate_gate_1(out_dir: Path) -> Dict[str, Any]:
    """Gate 1: Stage 1 HF sweep verifies >= 2 usable carriers in 18.5-21.5 kHz."""
    sweep_path = Path(out_dir) / Path(DEFAULT_SWEEP_REPORT_PATH).name
    report = load_json_opt(sweep_path)
    if not report:
        return {
            "gate": 1,
            "name": "hf_sweep_passband_characterization",
            "status": "PENDING",
            "reason": f"no HF sweep report found at {sweep_path}",
        }

    status = str(report.get("status") or "")
    if status in _PENDING_SWEEP_STATUSES:
        return {
            "gate": 1,
            "name": "hf_sweep_passband_characterization",
            "status": "PENDING",
            "reason": f"latest HF sweep ran in standby ({status})",
        }

    passband = report.get("passband") or {}
    usable = bool(passband.get("usable"))
    carriers = (
        passband.get("usable_carriers_hz")
        or passband.get("selected_carriers_hz")
        or []
    )
    carrier_count = len(carriers) if isinstance(carriers, list) else 0

    failures: List[str] = []
    if status != "OK":
        failures.append(f"sweep status={status}")
    if not usable:
        failures.append("HF passband marked unusable")
    if carrier_count < MIN_USABLE_CARRIERS:
        failures.append(
            f"usable carriers {carrier_count} < required {MIN_USABLE_CARRIERS}"
        )

    if failures:
        return {
            "gate": 1,
            "name": "hf_sweep_passband_characterization",
            "status": "FAIL",
            "reason": "; ".join(failures),
            "usable_carriers": carrier_count,
        }

    return {
        "gate": 1,
        "name": "hf_sweep_passband_characterization",
        "status": "PASS",
        "reason": f"HF sweep verified {carrier_count} usable passband carrier(s)",
        "usable_carriers": carrier_count,
    }


def evaluate_gate_2(out_dir: Path) -> Dict[str, Any]:
    """Gate 2: Stage 2 half-duplex modem decodes >= 1 CRC-16 verified packet offline."""
    jsonl_path = Path(out_dir) / Path(DEFAULT_EVENTS_JSONL_PATH).name
    if not jsonl_path.is_file():
        return {
            "gate": 2,
            "name": "half_duplex_packet_decode",
            "status": "PENDING",
            "reason": f"no modem event log found at {jsonl_path}",
            "valid_packets": 0,
        }

    records = load_jsonl(jsonl_path, skip_invalid=True)
    rx_records = [
        r for r in records if r.get("stage") == "stage2_modem_rx"
    ]
    if not rx_records:
        return {
            "gate": 2,
            "name": "half_duplex_packet_decode",
            "status": "PENDING",
            "reason": f"no stage2_modem_rx records found in {jsonl_path}",
            "valid_packets": 0,
        }

    valid_packets = sum(
        1
        for r in rx_records
        if r.get("status") == "OK"
        and r.get("decoded") is True
        and r.get("crc_ok") is True
    )
    if valid_packets > 0:
        return {
            "gate": 2,
            "name": "half_duplex_packet_decode",
            "status": "PASS",
            "reason": f"verified {valid_packets} CRC-16 decoded packet(s) across {len(rx_records)} RX run(s)",
            "valid_packets": valid_packets,
            "rx_runs": len(rx_records),
        }

    return {
        "gate": 2,
        "name": "half_duplex_packet_decode",
        "status": "FAIL",
        "reason": f"{len(rx_records)} RX run(s) logged with zero CRC-16 verified packets",
        "valid_packets": 0,
        "rx_runs": len(rx_records),
    }


def evaluate_gate_3(out_dir: Path) -> Dict[str, Any]:
    """Gate 3: 20-minute soak keeps combined pipeline RSS < 350 MB with zero OOM events."""
    return evaluate_soak_gate(
        out_dir,
        gate_number=3,
        gate_name="soak_20m_rss_under_350mb",
        soak_filename="latest_soak.json",
        min_duration_sec=MIN_SOAK_DURATION_SEC,
        rss_budget_mb=RSS_BUDGET_MB,
        use_nominal_duration=True,
    )


def evaluate_all_gates(out_dir: Path = Path(DEFAULT_OUT_DIR)) -> Dict[str, Any]:
    g1 = evaluate_gate_1(out_dir)
    g2 = evaluate_gate_2(out_dir)
    g3 = evaluate_gate_3(out_dir)
    return assemble_gate_report(
        out_dir,
        [g1, g2, g3],
        gate4_name="production_promotion",
        ready_reason=(
            "Gates 1-3 passed; eligible for production promotion into "
            "deck/talk_ptt.py, deck/rf_collector.py, and deck/index.html"
        ),
        targets=[
            "deck/talk_ptt.py (shared ALSA PCM 0,8 lock coordination)",
            "deck/rf_collector.py (optional ultrasonic sideband status)",
            "deck/index.html (optional sideband telemetry indicator)",
        ],
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    return run_gates_cli(
        description="Evaluate ultrasonic_modem lab graduation gates (Gates 1-4).",
        banner="ULTRASONIC-MODEM GATES",
        default_out_dir=Path(DEFAULT_OUT_DIR),
        evaluate_fn=lambda args: evaluate_all_gates(args.out_dir),
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
