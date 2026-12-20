#!/usr/bin/env python3
"""20-minute combined production + lab RSS soak sampler for optical_probe Gate 3.

Samples /proc VmRSS across production deck daemons and optical_probe workers,
checks dmesg for OOM kills if accessible, and writes structured JSON to
``<out_dir>/latest_soak.json``.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Sequence, Tuple

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.gates import (
    DEFAULT_PIPELINE_PROC_PATTERNS,
    DEFAULT_RSS_BUDGET_MB,
    check_dmesg_oom,
    run_rss_soak,
    run_soak_cli,
)
from deck.lab.optical_probe import DEFAULT_RUNTIME_DIR, MODULE_NAME

PROC_PATTERNS: Tuple[str, ...] = (
    *DEFAULT_PIPELINE_PROC_PATTERNS,
    "optical_probe",
    "witness.py",
)


def run_soak(
    samples_count: int = 21,
    interval_sec: float = 60.0,
    soak_seconds: Optional[float] = None,
    out_dir: Path = DEFAULT_RUNTIME_DIR,
    rss_budget_mb: float = DEFAULT_RSS_BUDGET_MB,
    sample_fn: Optional[Callable[[], Tuple[float, Dict[str, float]]]] = None,
    oom_fn: Callable[[], Dict[str, Any]] = check_dmesg_oom,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Run an RSS & OOM soak test and record ``latest_soak.json``."""
    return run_rss_soak(
        module_name=MODULE_NAME,
        out_dir=out_dir,
        samples_count=samples_count,
        interval_sec=interval_sec,
        soak_seconds=soak_seconds,
        rss_budget_mb=rss_budget_mb,
        proc_patterns=PROC_PATTERNS,
        sample_fn=sample_fn,
        oom_fn=oom_fn,
        sleep_fn=sleep_fn,
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    return run_soak_cli(
        module_name=MODULE_NAME,
        description="20-minute RSS & OOM soak monitor for optical_probe Gate 3.",
        banner="OPTICAL-PROBE SOAK",
        default_out_dir=DEFAULT_RUNTIME_DIR,
        proc_patterns=PROC_PATTERNS,
        default_rss_budget_mb=DEFAULT_RSS_BUDGET_MB,
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
