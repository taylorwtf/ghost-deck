#!/usr/bin/env python3
"""20-minute combined production + lab RSS soak sampler for Gate 3.

Isolated from deck/soak_sample.py. Samples /proc VmRSS across production deck
daemons and lab RTL-SDR workers, checks dmesg for OOM kills if accessible,
and writes structured JSON to deck/lab/rtl_sdr/out/latest_soak.json.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

try:
    from deck.brand import add_banner_args, format_status, print_banner
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _deck_dir = Path(__file__).resolve().parents[2]
    if str(_deck_dir) not in sys.path:
        sys.path.append(str(_deck_dir))
    from brand import add_banner_args, format_status, print_banner  # type: ignore

try:
    from . import DEFAULT_OUT_DIR, RSS_BUDGET_MB
    from .usb_env import sample_pipeline_rss
    from ..runtime import write_json_atomic as _runtime_write_json_atomic
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _pkg_dir = Path(__file__).resolve().parent
    _lab_dir = _pkg_dir.parent
    if str(_lab_dir) not in sys.path:
        sys.path.append(str(_lab_dir))
    if str(_pkg_dir) not in sys.path:
        sys.path.insert(0, str(_pkg_dir))
    from __init__ import DEFAULT_OUT_DIR, RSS_BUDGET_MB  # type: ignore
    from usb_env import sample_pipeline_rss  # type: ignore
    from runtime import write_json_atomic as _runtime_write_json_atomic  # type: ignore


_OOM_RE = re.compile(r"(out of memory|oom-killer|killed process)", re.IGNORECASE)


def _check_dmesg_oom() -> Dict[str, Any]:
    try:
        proc = subprocess.run(["dmesg"], capture_output=True, text=True, timeout=3, check=False)
        if proc.returncode != 0:
            return {"accessible": False, "oom_events": []}
        hits = [line.strip() for line in proc.stdout.splitlines() if _OOM_RE.search(line)]
        return {"accessible": True, "oom_events": hits[-20:]}
    except (OSError, subprocess.SubprocessError):
        return {"accessible": False, "oom_events": []}


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    _runtime_write_json_atomic(path, payload, dir_mode=0o700)


def run_soak(
    samples_count: int = 21,
    interval_sec: float = 60.0,
    out_dir: Path = DEFAULT_OUT_DIR,
    rss_budget_mb: float = RSS_BUDGET_MB,
    sample_fn: Callable[[], Dict[str, Any]] = sample_pipeline_rss,
    oom_fn: Callable[[], Dict[str, Any]] = _check_dmesg_oom,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Run an RSS soak test (default: 21 samples @ 60s = 20 minutes elapsed)."""
    ts_start = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    ts_slug = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    t0 = time.monotonic()

    oom_pre = oom_fn()
    samples: List[Dict[str, Any]] = []
    peak_total_mb = 0.0
    peak_lab_mb = 0.0
    min_avail_mb: Optional[float] = None

    for idx in range(max(1, samples_count)):
        s = sample_fn()
        samples.append({
            "ts": s["ts"],
            "production_rss_mb": s["production_rss_mb"],
            "lab_rss_mb": s["lab_rss_mb"],
            "total_rss_mb": s["total_rss_mb"],
            "mem_available_mb": s["mem_available_mb"],
            "process_count": s["process_count"],
        })
        peak_total_mb = max(peak_total_mb, float(s["total_rss_mb"]))
        peak_lab_mb = max(peak_lab_mb, float(s["lab_rss_mb"]))
        if s["mem_available_mb"] is not None:
            avail = float(s["mem_available_mb"])
            min_avail_mb = avail if min_avail_mb is None else min(min_avail_mb, avail)
        if idx + 1 < samples_count:
            sleep_fn(interval_sec)

    oom_post = oom_fn()
    new_oom = [e for e in oom_post["oom_events"] if e not in oom_pre["oom_events"]]
    elapsed_sec = round(time.monotonic() - t0, 2)
    duration_nominal_sec = round(max(0, samples_count - 1) * interval_sec, 2)

    passed = peak_total_mb < rss_budget_mb and len(new_oom) == 0
    report: Dict[str, Any] = {
        "schema_version": 1,
        "ts_start": ts_start,
        "ts_end": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "status": "PASS" if passed else "FAIL",
        "rss_budget_mb": rss_budget_mb,
        "peak_total_rss_mb": round(peak_total_mb, 2),
        "peak_lab_rss_mb": round(peak_lab_mb, 2),
        "min_mem_available_mb": round(min_avail_mb, 2) if min_avail_mb is not None else None,
        "samples_count": len(samples),
        "interval_sec": interval_sec,
        "duration_nominal_sec": duration_nominal_sec,
        "elapsed_sec": elapsed_sec,
        "dmesg_accessible": oom_post["accessible"],
        "new_oom_events": new_oom,
        "samples": samples,
    }

    out_path = Path(out_dir)
    soak_file = out_path / f"soak_{ts_slug}.json"
    latest_file = out_path / "latest_soak.json"
    _atomic_write_json(soak_file, report)
    _atomic_write_json(latest_file, report)
    report["soak_file"] = str(soak_file)
    report["latest_file"] = str(latest_file)
    return report


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="20-minute RSS & OOM soak monitor for RTL-SDR lab Gate 3.")
    p.add_argument("--samples", type=int, default=21, help="Number of RSS samples (default: 21 = 20 min @ 60s).")
    p.add_argument("--interval", type=float, default=60.0, help="Seconds between samples (default: 60.0).")
    p.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="Output directory for soak reports.")
    p.add_argument("--rss-budget-mb", type=float, default=RSS_BUDGET_MB, help="Total RSS budget in MB (default: 350).")
    add_banner_args(p)
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    report = run_soak(
        samples_count=args.samples,
        interval_sec=args.interval,
        out_dir=args.out_dir,
        rss_budget_mb=args.rss_budget_mb,
    )
    if not args.quiet:
        summary = (
            f"status={report['status']} peak_total={report['peak_total_rss_mb']}MB "
            f"(budget={report['rss_budget_mb']}MB) oom={len(report['new_oom_events'])} "
            f"report={report['soak_file']}"
        )
        if not print_banner(
            "rtl-lab-soak",
            summary,
            quiet=args.quiet,
            no_banner=args.no_banner,
        ):
            print(format_status("rtl-lab-soak", summary))
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
