#!/usr/bin/env python3
"""Graduation gate evaluator for promoting RTL-SDR lab spike into production.

Evaluates recorded on-device artifacts in deck/lab/rtl_sdr/out/ against:
- Gate 1: rtl_test sustains >= 60s with acceptable sample loss & zero USB brownouts
- Gate 2: Live 433 MHz ISM or 1090 MHz ADS-B decode succeeds offline (>= 1 real frame)
- Gate 3: 20-minute soak test keeps total pipeline RSS < 350 MB with zero OOM events and zero restarts
- Gate 4: Production integration into deck/rf_collector.py, deck/index.html,
          and optional deck/amap_es56.js (BLOCKED until Gates 1-3 all PASS)
"""

from __future__ import annotations

import json
import math
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any, BinaryIO, Dict, Iterator, List, Optional, Sequence

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.gates import (
    assemble_gate_report,
    evaluate_soak_gate,
    run_gates_cli,
)
from deck.lab.rtl_sdr import (
    DEFAULT_MAX_LOSS_PCT,
    DEFAULT_MAX_LOST_BYTES,
    DEFAULT_OUT_DIR,
    RSS_BUDGET_MB,
)
from deck.lab.runtime import (
    JSON_LOAD_MISSING,
    JSON_LOAD_OK,
    load_json_with_status,
)


MIN_PROBE_DURATION_SEC = 60.0
MIN_SOAK_DURATION_SEC = 20 * 60.0  # 1200 seconds

# Capture file read ceilings to protect the 350 MB tablet RSS budget.
# MAX_CAPTURE_FILE_BYTES aligns with RtlCaptureRunner.max_output_bytes (50 MiB).
MAX_CAPTURE_FILE_BYTES = 50 * 1024 * 1024
MAX_CAPTURE_LINE_BYTES = 64 * 1024

_CAPTURE_FILE_RE = re.compile(r"^capture_.*\.jsonl(?:\.[0-9]+)?$")
_ADSB_RAW_HEX_RE = re.compile(r"^(?:[0-9A-Fa-f]{14}|[0-9A-Fa-f]{28})$")


def _is_regular_capture_file(path: Path) -> bool:
    """Return True only if path is a regular file without following symlinks."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode)


def _open_regular_capture_file(path: Path) -> Optional[BinaryIO]:
    """Open a regular capture file safely without following symlinks or blocking."""
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(os.fspath(path), flags)
    except OSError:
        return None

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return None
        return os.fdopen(fd, "rb")
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        return None


def _iter_bounded_capture_lines(
    fh: BinaryIO,
    *,
    max_file_bytes: int = MAX_CAPTURE_FILE_BYTES,
    max_line_bytes: int = MAX_CAPTURE_LINE_BYTES,
) -> Iterator[str]:
    """Stream UTF-8 lines from fh while enforcing per-file and per-line byte caps.

    Oversized lines (or fragments without a newline that exceed max_line_bytes)
    are discarded incrementally without buffering unbounded bytes in memory.
    """
    if max_file_bytes <= 0 or max_line_bytes <= 0:
        return

    bytes_read = 0
    skipping_oversized_line = False
    while bytes_read < max_file_bytes:
        remaining_file = max_file_bytes - bytes_read
        read_limit = min(max_line_bytes + 1, remaining_file)
        chunk = fh.readline(read_limit)
        if not chunk:
            break
        bytes_read += len(chunk)

        has_newline = chunk.endswith(b"\n")
        if skipping_oversized_line:
            if has_newline:
                skipping_oversized_line = False
            continue

        if len(chunk) > max_line_bytes:
            if not has_newline:
                skipping_oversized_line = True
            continue

        yield chunk.decode("utf-8", errors="replace")


def _as_finite_number(value: Any) -> Optional[float]:
    """Return finite float if value is a JSON numeric value (excluding bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    fval = float(value)
    return fval if math.isfinite(fval) else None


def _as_non_negative_int(value: Any) -> Optional[int]:
    """Return non-negative int if value is an integer-valued finite number (excluding bool)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if math.isfinite(value) and value >= 0.0 and value.is_integer():
            return int(value)
    return None


def evaluate_gate_1(out_dir: Path) -> Dict[str, Any]:
    """Gate 1: rtl_test sustains >= 60s with acceptable sample loss & zero brownouts."""
    probe_path = out_dir / "latest_probe.json"
    load_res = load_json_with_status(probe_path)
    if load_res.status == JSON_LOAD_MISSING:
        return {
            "gate": 1,
            "name": "rtl_test_60s_stability",
            "status": "PENDING",
            "reason": f"no probe report found at {probe_path}",
        }
    if load_res.status != JSON_LOAD_OK or load_res.data is None:
        return {
            "gate": 1,
            "name": "rtl_test_60s_stability",
            "status": "FAIL",
            "reason": load_res.reason or f"invalid probe report at {probe_path}",
        }
    probe = load_res.data

    overall_status = probe.get("overall_status")
    raw_checks = probe.get("checks")
    checks = raw_checks if isinstance(raw_checks, dict) else {}
    raw_perm = checks.get("dev_bus_usb_permissions")
    perm = raw_perm if isinstance(raw_perm, dict) else {}

    if overall_status == "STANDBY" and perm.get("status") != "FAIL":
        return {
            "gate": 1,
            "name": "rtl_test_60s_stability",
            "status": "PENDING",
            "reason": "latest probe ran in STANDBY (no RTL2832U dongle attached)",
        }

    raw_rtl = checks.get("rtl_test")
    rtl = raw_rtl if isinstance(raw_rtl, dict) else {}
    raw_vbus = checks.get("otg_vbus")
    vbus = raw_vbus if isinstance(raw_vbus, dict) else {}
    rss_budget = checks.get("rss_budget")
    usb_reset = bool(vbus.get("usb_reset_detected"))

    raw_metrics = rtl.get("metrics")
    metrics = raw_metrics if isinstance(raw_metrics, dict) else {}

    failures: List[str] = []
    if overall_status != "PASS":
        failures.append(f"probe overall_status={overall_status!r} (expected 'PASS')")
    if perm.get("status") != "PASS":
        failures.append(f"/dev/bus/usb permissions: {perm.get('status')}")
    if rtl.get("status") != "PASS":
        failures.append(f"rtl_test status={rtl.get('status')} ({rtl.get('reason')})")
    if rtl.get("early_exit") is True:
        failures.append("rtl_test exited early before requested duration")

    if "total_lost_bytes" in metrics:
        raw_lost_bytes = metrics["total_lost_bytes"]
        lost_bytes = _as_finite_number(raw_lost_bytes)
        if lost_bytes is None or lost_bytes < 0.0:
            failures.append(
                f"rtl_test metrics.total_lost_bytes is invalid ({raw_lost_bytes!r})"
            )
        elif lost_bytes > DEFAULT_MAX_LOST_BYTES:
            lost_bytes_fmt = int(lost_bytes) if lost_bytes.is_integer() else lost_bytes
            failures.append(
                f"rtl_test total_lost_bytes {lost_bytes_fmt} > max {DEFAULT_MAX_LOST_BYTES}"
            )

    if "sample_loss_pct" in metrics:
        raw_loss_pct = metrics["sample_loss_pct"]
        loss_pct = _as_finite_number(raw_loss_pct)
        if loss_pct is None or loss_pct < 0.0:
            failures.append(
                f"rtl_test metrics.sample_loss_pct is invalid ({raw_loss_pct!r})"
            )
        elif loss_pct > DEFAULT_MAX_LOSS_PCT:
            failures.append(
                f"rtl_test sample_loss_pct {loss_pct}% > max {DEFAULT_MAX_LOSS_PCT}%"
            )

    raw_elapsed = rtl.get("elapsed_sec")
    elapsed = _as_finite_number(raw_elapsed)
    if elapsed is None:
        elapsed_out = 0.0
        failures.append(f"rtl_test elapsed_sec is missing or invalid ({raw_elapsed!r})")
    else:
        elapsed_out = elapsed
        if elapsed < MIN_PROBE_DURATION_SEC:
            failures.append(f"rtl_test elapsed {elapsed}s < required {MIN_PROBE_DURATION_SEC}s")

    if usb_reset or vbus.get("status") != "PASS":
        failures.append(f"OTG VBUS check status={vbus.get('status')} usb_reset={usb_reset}")
    if vbus.get("dmesg_accessible") is not True:
        failures.append(
            f"OTG VBUS dmesg_accessible={vbus.get('dmesg_accessible')!r} (expected True)"
        )
    for snap_name in ("pre", "post"):
        if snap_name in vbus and vbus[snap_name] is not None:
            snap = vbus[snap_name]
            if not isinstance(snap, dict):
                failures.append(f"OTG VBUS {snap_name} snapshot is malformed ({snap!r})")
            elif snap.get("dmesg_accessible") is not True:
                failures.append(
                    f"OTG VBUS {snap_name}.dmesg_accessible={snap.get('dmesg_accessible')!r} "
                    "(expected True)"
                )

    vbus_warning_sources: List[tuple[str, Dict[str, Any]]] = [("otg_vbus", vbus)]
    if isinstance(vbus.get("post"), dict):
        vbus_warning_sources.append(("otg_vbus.post", vbus["post"]))
    for src_name, src in vbus_warning_sources:
        if "new_dmesg_usb_warning_count" in src:
            raw_warn_count = src["new_dmesg_usb_warning_count"]
            warn_count = _as_non_negative_int(raw_warn_count)
            if warn_count is None:
                failures.append(
                    f"{src_name}.new_dmesg_usb_warning_count is invalid ({raw_warn_count!r})"
                )
            elif warn_count > 0:
                failures.append(
                    f"{src_name} reported {warn_count} new dmesg USB/VBUS warning(s)"
                )
        if "new_dmesg_usb_warnings" in src:
            raw_warnings = src["new_dmesg_usb_warnings"]
            if not isinstance(raw_warnings, list):
                failures.append(
                    f"{src_name}.new_dmesg_usb_warnings is invalid ({raw_warnings!r})"
                )
            elif len(raw_warnings) > 0:
                failures.append(
                    f"{src_name} reported {len(raw_warnings)} new dmesg USB/VBUS warning(s)"
                )

    if not isinstance(rss_budget, dict):
        failures.append("RSS budget check is missing or malformed")
    else:
        rss_status = rss_budget.get("status")
        raw_peak = rss_budget.get("peak_total_rss_mb")
        raw_budget = rss_budget.get("budget_mb")
        peak = _as_finite_number(raw_peak)
        budget = _as_finite_number(raw_budget)
        if rss_status != "PASS":
            failures.append(
                f"RSS budget check status={rss_status} (peak={raw_peak} MB / {raw_budget} MB)"
            )
        if peak is None or peak < 0.0:
            failures.append(
                f"RSS budget peak_total_rss_mb is missing or invalid ({raw_peak!r})"
            )
        if budget is None or budget <= 0.0:
            failures.append(
                f"RSS budget budget_mb is missing or invalid ({raw_budget!r})"
            )
        if peak is not None and budget is not None and peak >= budget:
            failures.append(f"RSS budget exceeded: peak={peak} MB / {budget} MB")

    if failures:
        return {
            "gate": 1,
            "name": "rtl_test_60s_stability",
            "status": "FAIL",
            "reason": "; ".join(failures),
            "power_mode": probe.get("power_mode"),
            "elapsed_sec": elapsed_out,
        }

    return {
        "gate": 1,
        "name": "rtl_test_60s_stability",
        "status": "PASS",
        "reason": f"rtl_test sustained {elapsed_out}s with zero USB brownouts ({probe.get('power_mode')})",
        "power_mode": probe.get("power_mode"),
        "elapsed_sec": elapsed_out,
        "tuner": metrics.get("tuner"),
        "ppm_offset": metrics.get("ppm_offset"),
    }


def evaluate_gate_2(out_dir: Path) -> Dict[str, Any]:
    """Gate 2: >= 1 authentic decoded 433 MHz ISM or 1090 MHz ADS-B frame logged offline."""
    capture_files = sorted(
        p
        for p in out_dir.glob("capture_*.jsonl*")
        if _CAPTURE_FILE_RE.fullmatch(p.name) is not None and _is_regular_capture_file(p)
    )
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
        fh = _open_regular_capture_file(cf)
        if fh is None:
            continue
        checked_files.append(cf.name)
        try:
            with fh:
                for raw_line in _iter_bounded_capture_lines(
                    fh,
                    max_file_bytes=MAX_CAPTURE_FILE_BYTES,
                    max_line_bytes=MAX_CAPTURE_LINE_BYTES,
                ):
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    mode = rec.get("mode")
                    source = rec.get("source")
                    frame = rec.get("frame")
                    raw_hex = rec.get("raw_hex")
                    if mode == "ism433" and source == "rtl_433" and isinstance(frame, dict) and bool(frame):
                        valid_ism += 1
                    elif (
                        mode == "adsb1090"
                        and source == "dump1090"
                        and isinstance(raw_hex, str)
                        and _ADSB_RAW_HEX_RE.fullmatch(raw_hex) is not None
                    ):
                        valid_adsb += 1
        except OSError:
            continue

    if not checked_files:
        return {
            "gate": 2,
            "name": "real_signal_offline_decode",
            "status": "PENDING",
            "reason": f"no capture JSONL files found in {out_dir}",
            "valid_frames": 0,
        }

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
    """Gate 3: 20-minute soak keeps total pipeline RSS < 350 MB with zero OOM events and zero restarts."""
    return evaluate_soak_gate(
        out_dir,
        gate_number=3,
        gate_name="soak_20m_rss_under_350mb",
        soak_filename="latest_soak.json",
        min_duration_sec=MIN_SOAK_DURATION_SEC,
        rss_budget_mb=RSS_BUDGET_MB,
        use_nominal_duration=False,
        max_production_restarts=0,
    )


def evaluate_all_gates(out_dir: Path = DEFAULT_OUT_DIR) -> Dict[str, Any]:
    g1 = evaluate_gate_1(out_dir)
    g2 = evaluate_gate_2(out_dir)
    g3 = evaluate_gate_3(out_dir)
    return assemble_gate_report(
        out_dir,
        [g1, g2, g3],
        gate4_name="production_integration",
        ready_reason=(
            "Gates 1-3 passed; eligible for production promotion into deck/rf_collector.py, "
            "deck/index.html, and optional deck/amap_es56.js"
        ),
        targets=[
            "deck/rf_collector.py:L204",
            "deck/index.html:L906",
            "deck/index.html:L1026",
            "deck/index.html:L1993",
            "deck/amap_es56.js (optional ADS-B tracks)",
        ],
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    return run_gates_cli(
        description="Evaluate RTL-SDR lab graduation gates (Gates 1-4).",
        banner="RTL-LAB GATES",
        default_out_dir=DEFAULT_OUT_DIR,
        evaluate_fn=lambda args: evaluate_all_gates(args.out_dir),
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
