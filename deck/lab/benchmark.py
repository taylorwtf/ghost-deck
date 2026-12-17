#!/usr/bin/env python3
"""Latency, VmRSS, MemAvailable, and CPU thermal benchmark harness for Ghost Deck lab.

Runs repeated isolated inference subprocesses (default 10 runs) under strict
resource caps (pinned 2-4 threads, nice priority, 150 MB RSS limit, per-job
timeout) and evaluates hardware graduation gates from STAGE2_REPORT.md.
"""

import argparse
import json
import math
import os
import statistics
import sys
import time

LAB_DIR = os.path.dirname(os.path.abspath(__file__))
if LAB_DIR not in sys.path:
    sys.path.insert(0, LAB_DIR)

from runtime import (  # noqa: E402
    DEFAULT_MAX_RSS_MB,
    DEFAULT_NICE,
    DEFAULT_THREADS,
    DEFAULT_TIMEOUT_S,
    clamp_threads,
    read_mem_available_mb,
    read_pipeline_rss_kb,
    read_thermal_zones,
    run_guarded_subprocess,
)

try:
    from . import DEFAULT_MAX_TEMP_C, PIPELINE_RSS_BUDGET_MB
except ImportError:  # pragma: no cover - direct script execution
    DEFAULT_MAX_TEMP_C = 75.0
    PIPELINE_RSS_BUDGET_MB = 350.0


def _percentile(sorted_vals, pct):
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 2)
    idx = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return round(sorted_vals[lo], 2)
    frac = idx - lo
    return round(sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo]), 2)


def _build_stt_cmd(args, pinned_threads):
    cmd = [
        sys.executable,
        os.path.join(LAB_DIR, "stt_runner.py"),
        "--threads",
        str(pinned_threads),
        "--nice",
        str(args.nice),
        "--max-rss-mb",
        str(args.max_rss_mb),
        "--timeout-s",
        str(args.timeout_s),
    ]
    if args.wav:
        cmd.extend(["--wav", args.wav])
    else:
        cmd.append("--latest")
    if args.talk_dir:
        cmd.extend(["--talk-dir", args.talk_dir])
    if args.model:
        cmd.extend(["--model", args.model])
    if args.model_sha256:
        cmd.extend(["--model-sha256", args.model_sha256])
    if args.checksums:
        cmd.extend(["--checksums", args.checksums])
    if args.whisper_bin:
        cmd.extend(["--whisper-bin", args.whisper_bin])
    return cmd


def _build_rf_cmd(args):
    cmd = [
        sys.executable,
        os.path.join(LAB_DIR, "rf_anomaly.py"),
        "--nice",
        str(args.nice),
    ]
    if args.db:
        cmd.extend(["--db", args.db])
    if args.state:
        cmd.extend(["--state", args.state])
    if args.lte_state:
        cmd.extend(["--lte-state", args.lte_state])
    if args.weights:
        cmd.extend(["--weights", args.weights])
    if args.weights_sha256:
        cmd.extend(["--weights-sha256", args.weights_sha256])
    if args.checksums:
        cmd.extend(["--checksums", args.checksums])
    return cmd


def run_benchmark_suite(
    mode,
    cmd,
    *,
    runs=10,
    threads=DEFAULT_THREADS,
    nice_value=DEFAULT_NICE,
    max_rss_mb=DEFAULT_MAX_RSS_MB,
    timeout_s=DEFAULT_TIMEOUT_S,
    max_temp_c=DEFAULT_MAX_TEMP_C,
    thermal_root="/sys/class/thermal",
):
    """Execute ``runs`` back-to-back isolated inference subprocesses and aggregate metrics."""
    pinned_threads = clamp_threads(threads)
    n_runs = max(1, int(runs))
    per_run = []
    latencies = []
    peak_rss_mb_all = 0.0
    peak_pipeline_rss_mb_all = 0.0
    min_mem_avail = None
    peak_temp_c = None
    limit_kills = 0
    timeouts = 0
    statuses = []

    for i in range(1, n_runs + 1):
        mem_before = read_mem_available_mb()
        therm_before = read_thermal_zones(thermal_root=thermal_root)
        base_pipeline_kb = read_pipeline_rss_kb()

        res = run_guarded_subprocess(
            cmd,
            max_rss_mb=max_rss_mb,
            timeout_s=timeout_s,
            nice_value=nice_value,
            threads=pinned_threads,
        )

        mem_after = read_mem_available_mb()
        therm_after = read_thermal_zones(thermal_root=thermal_root)
        # Estimate total pipeline RSS = production daemons + peak lab worker RSS
        est_pipeline_mb = round((base_pipeline_kb + res["peak_rss_kb"]) / 1024.0, 2)

        worker_status = res["status"]
        worker_payload = None
        if res["stdout"].strip():
            try:
                worker_payload = json.loads(res["stdout"])
                if isinstance(worker_payload, dict) and worker_payload.get("status"):
                    worker_status = worker_payload["status"]
            except ValueError:
                pass

        if res["rss_limit_exceeded"]:
            limit_kills += 1
        if res["timed_out"]:
            timeouts += 1

        latencies.append(res["wall_clock_ms"])
        peak_rss_mb_all = max(peak_rss_mb_all, res["peak_rss_mb"])
        peak_pipeline_rss_mb_all = max(peak_pipeline_rss_mb_all, est_pipeline_mb)

        for m in (mem_before, mem_after):
            if m is not None:
                min_mem_avail = m if min_mem_avail is None else min(min_mem_avail, m)

        run_temp_max = None
        for t_info in (therm_before, therm_after):
            tc = t_info.get("max_temp_c")
            if tc is not None:
                run_temp_max = tc if run_temp_max is None else max(run_temp_max, tc)
                peak_temp_c = tc if peak_temp_c is None else max(peak_temp_c, tc)

        statuses.append(worker_status)
        per_run.append(
            {
                "run": i,
                "runner_status": res["status"],
                "worker_status": worker_status,
                "wall_clock_ms": res["wall_clock_ms"],
                "peak_rss_kb": res["peak_rss_kb"],
                "peak_rss_mb": res["peak_rss_mb"],
                "estimated_pipeline_rss_mb": est_pipeline_mb,
                "mem_available_before_mb": mem_before,
                "mem_available_after_mb": mem_after,
                "cpu_temp_max_c": run_temp_max,
                "rss_limit_exceeded": res["rss_limit_exceeded"],
                "timed_out": res["timed_out"],
            }
        )

    sorted_lat = sorted(latencies)
    latency_summary = {
        "min_ms": round(sorted_lat[0], 2) if sorted_lat else None,
        "median_ms": round(statistics.median(sorted_lat), 2) if sorted_lat else None,
        "mean_ms": round(statistics.mean(sorted_lat), 2) if sorted_lat else None,
        "p95_ms": _percentile(sorted_lat, 95),
        "max_ms": round(sorted_lat[-1], 2) if sorted_lat else None,
    }

    thermal_under_limit = None if peak_temp_c is None else (peak_temp_c <= float(max_temp_c))
    gates = {
        "peak_rss_under_150mb": peak_rss_mb_all <= float(max_rss_mb),
        "pipeline_rss_under_350mb": peak_pipeline_rss_mb_all <= float(PIPELINE_RSS_BUDGET_MB),
        "zero_limit_kills": (limit_kills == 0 and timeouts == 0),
        "thermal_under_limit": thermal_under_limit,
    }

    if all(s == "STANDBY" for s in statuses):
        overall_status = "STANDBY"
    elif all(s == "UNAVAILABLE" for s in statuses):
        overall_status = "UNAVAILABLE"
    elif limit_kills > 0 or timeouts > 0 or any(s not in ("OK", "STANDBY") for s in statuses):
        overall_status = "DEGRADED"
    else:
        overall_status = "OK"

    return {
        "ts": time.strftime("%FT%T%z"),
        "mode": mode,
        "status": overall_status,
        "offline": True,
        "network_calls": 0,
        "config": {
            "runs": n_runs,
            "threads": pinned_threads,
            "nice": int(nice_value),
            "max_rss_mb": float(max_rss_mb),
            "pipeline_rss_budget_mb": float(PIPELINE_RSS_BUDGET_MB),
            "timeout_s": float(timeout_s),
            "max_temp_c": float(max_temp_c),
        },
        "summary": {
            "latency": latency_summary,
            "peak_rss_mb": round(peak_rss_mb_all, 2),
            "peak_pipeline_rss_mb": round(peak_pipeline_rss_mb_all, 2),
            "min_mem_available_mb": min_mem_avail,
            "peak_cpu_temp_c": peak_temp_c,
            "rss_limit_kills": limit_kills,
            "timeouts": timeouts,
        },
        "graduation_gates": gates,
        "runs": per_run,
    }


def build_arg_parser():
    p = argparse.ArgumentParser(description="Latency, RSS, and thermal benchmark harness (Ghost Deck lab)")
    p.add_argument("--mode", choices=("stt", "rf", "all"), default="rf", help="Workload to benchmark")
    p.add_argument("--runs", type=int, default=10, help="Number of back-to-back runs (default 10)")
    p.add_argument("--threads", type=int, default=DEFAULT_THREADS, help="CPU worker threads (clamped 2-4)")
    p.add_argument("--nice", type=int, default=DEFAULT_NICE, help="Process nice priority (0-19)")
    p.add_argument("--max-rss-mb", type=float, default=DEFAULT_MAX_RSS_MB, help="Hard RSS cap in MiB")
    p.add_argument("--timeout-s", type=float, default=DEFAULT_TIMEOUT_S, help="Per-job timeout in seconds")
    p.add_argument("--max-temp-c", type=float, default=DEFAULT_MAX_TEMP_C, help="Thermal ceiling in Celsius")
    p.add_argument("--thermal-root", default="/sys/class/thermal", help="Sysfs thermal directory")
    # STT options
    p.add_argument("--wav", default=None, help="WAV path for STT mode")
    p.add_argument("--talk-dir", default=None, help="Talk WAV directory for STT mode")
    p.add_argument("--model", default=None, help="Quantized whisper model path")
    p.add_argument("--model-sha256", default=None, help="Expected SHA-256 of whisper model")
    p.add_argument("--whisper-bin", default=None, help="Path to whisper-cli/main binary")
    # RF options
    p.add_argument("--db", default=None, help="Path to rf.db for RF mode")
    p.add_argument("--state", default=None, help="Path to deck_state.json for RF mode")
    p.add_argument("--lte-state", default=None, help="Path to lte_state.json for RF mode")
    p.add_argument("--weights", default=None, help="Optional RF scoring weights JSON")
    p.add_argument("--weights-sha256", default=None, help="Expected SHA-256 of RF weights JSON")
    p.add_argument("--checksums", default=None, help="Path to checksums.sha256 manifest")
    p.add_argument("--out", default=None, help="Optional output JSON file path")
    return p


def main(argv=None):
    args = build_arg_parser().parse_args(argv)
    pinned_threads = clamp_threads(args.threads)

    if args.mode == "all":
        suites = {
            "stt": run_benchmark_suite(
                "stt",
                _build_stt_cmd(args, pinned_threads),
                runs=args.runs,
                threads=pinned_threads,
                nice_value=args.nice,
                max_rss_mb=args.max_rss_mb,
                timeout_s=args.timeout_s,
                max_temp_c=args.max_temp_c,
                thermal_root=args.thermal_root,
            ),
            "rf": run_benchmark_suite(
                "rf",
                _build_rf_cmd(args),
                runs=args.runs,
                threads=pinned_threads,
                nice_value=args.nice,
                max_rss_mb=args.max_rss_mb,
                timeout_s=args.timeout_s,
                max_temp_c=args.max_temp_c,
                thermal_root=args.thermal_root,
            ),
        }
        result = {
            "ts": time.strftime("%FT%T%z"),
            "mode": "all",
            "offline": True,
            "network_calls": 0,
            "suites": suites,
        }
        ok = all(s["status"] in ("OK", "STANDBY") for s in suites.values())
    else:
        cmd = _build_stt_cmd(args, pinned_threads) if args.mode == "stt" else _build_rf_cmd(args)
        result = run_benchmark_suite(
            args.mode,
            cmd,
            runs=args.runs,
            threads=pinned_threads,
            nice_value=args.nice,
            max_rss_mb=args.max_rss_mb,
            timeout_s=args.timeout_s,
            max_temp_c=args.max_temp_c,
            thermal_root=args.thermal_root,
        )
        ok = result["status"] in ("OK", "STANDBY")

    payload = json.dumps(result, indent=2)
    if args.out:
        out_dir = os.path.dirname(os.path.abspath(args.out))
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(payload + "\n")
    print(payload)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
