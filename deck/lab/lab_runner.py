#!/usr/bin/env python3
"""
lab_runner.py - Isolated spike runner for Ghost Deck R&D experiments.

Executes experimental spike scripts located under deck/lab/ with:
- Configurable wall-clock timeout (default: 30s)
- Configurable RSS memory ceiling (default: 45 MB, hard cap: 50 MB)
- Process-group isolation (start_new_session=True) so timeouts/RSS kills clean up
  all child processes without touching production daemons.
- Artifacts written ONLY to deck/lab/state/ (never rf.db, deck_state.json, or
  production logs).

Pure Python standard library; zero external network calls.
"""

import argparse
import json
import os
import signal
import subprocess
import sys
import time


LAB_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_STATE_DIR = os.path.join(LAB_DIR, "state")
HARD_MAX_RSS_MB = 50.0
DEFAULT_MAX_RSS_MB = 45.0
DEFAULT_TIMEOUT_S = 30.0
POLL_INTERVAL_S = 0.05


def _is_within_dir(target_path, base_dir):
    real_target = os.path.realpath(target_path)
    real_base = os.path.realpath(base_dir)
    try:
        return os.path.commonpath([real_target, real_base]) == real_base
    except ValueError:
        return False


def _read_pid_rss_kb(pid):
    """Read VmRSS in KiB from /proc/<pid>/status; return 0 if unavailable."""
    try:
        with open(f"/proc/{pid}/status", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        return int(parts[1])
    except OSError:
        return 0
    return 0


def _read_pgid_rss_kb(pgid):
    """Sum VmRSS in KiB across all live processes in process group pgid."""
    total_kb = 0
    try:
        entries = os.listdir("/proc")
    except OSError:
        return _read_pid_rss_kb(pgid)

    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as fh:
                stat_text = fh.read()
            rparen = stat_text.rfind(")")
            if rparen == -1:
                continue
            fields = stat_text[rparen + 2:].split()
            # fields[0]=state, fields[1]=ppid, fields[2]=pgrp
            if len(fields) >= 3 and int(fields[2]) == pgid:
                total_kb += _read_pid_rss_kb(pid)
        except (OSError, ValueError):
            continue
    return total_kb


def _kill_process_group(pgid, grace_s=0.5):
    """Terminate an entire process group cleanly (SIGTERM then SIGKILL)."""
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except OSError:
        pass

    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        except OSError:
            break
        time.sleep(0.05)

    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except OSError:
        pass


def run_spike(
    script_path,
    script_args=None,
    timeout_s=DEFAULT_TIMEOUT_S,
    max_rss_mb=DEFAULT_MAX_RSS_MB,
    state_dir=DEFAULT_STATE_DIR,
    lab_root=LAB_DIR,
):
    """Run a spike script under deck/lab/ with wall-clock and RSS caps."""
    if script_args is None:
        script_args = []

    if timeout_s <= 0:
        raise ValueError("timeout_s must be positive")
    if max_rss_mb <= 0 or max_rss_mb > HARD_MAX_RSS_MB:
        raise ValueError(
            f"max_rss_mb must be > 0 and <= {HARD_MAX_RSS_MB:.0f} MB "
            f"(350 MB soak budget guardrail)"
        )

    abs_script = os.path.abspath(script_path)
    if not os.path.isfile(abs_script):
        raise FileNotFoundError(f"spike script not found: {abs_script}")
    if not _is_within_dir(abs_script, lab_root):
        raise PermissionError(
            f"refusing to execute script outside lab directory ({lab_root}): {abs_script}"
        )

    abs_state_dir = os.path.abspath(state_dir)
    os.makedirs(abs_state_dir, exist_ok=True)

    run_id = f"{os.path.splitext(os.path.basename(abs_script))[0]}_{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}_{os.getpid()}"
    stdout_path = os.path.join(abs_state_dir, f"{run_id}.stdout.log")
    stderr_path = os.path.join(abs_state_dir, f"{run_id}.stderr.log")
    report_path = os.path.join(abs_state_dir, f"{run_id}.report.json")

    cmd = [sys.executable, "-u", abs_script] + list(script_args)
    env = os.environ.copy()
    env["DECK_LAB_MODE"] = "1"
    env["DECK_LAB_STATE_DIR"] = abs_state_dir
    env["DECK_LAB_MAX_RSS_MB"] = str(max_rss_mb)

    max_rss_kb = int(max_rss_mb * 1024)
    start_wall = time.time()
    start_mono = time.monotonic()
    peak_rss_kb = 0
    status = "OK"
    reason = None
    exit_code = None

    with open(stdout_path, "wb") as out_fh, open(stderr_path, "wb") as err_fh:
        proc = subprocess.Popen(
            cmd,
            stdout=out_fh,
            stderr=err_fh,
            cwd=lab_root,
            env=env,
            start_new_session=True,
        )
        pgid = proc.pid

        try:
            while True:
                rc = proc.poll()
                rss_kb = _read_pgid_rss_kb(pgid)
                if rss_kb > peak_rss_kb:
                    peak_rss_kb = rss_kb

                if rc is not None:
                    exit_code = rc
                    if rc != 0:
                        status = "FAILED"
                        reason = f"spike exited with code {rc}"
                    break

                elapsed = time.monotonic() - start_mono
                if rss_kb > max_rss_kb:
                    status = "KILLED_RSS_LIMIT"
                    reason = (
                        f"RSS {rss_kb / 1024.0:.2f} MB exceeded ceiling "
                        f"{max_rss_mb:.2f} MB"
                    )
                    _kill_process_group(pgid)
                    proc.wait(timeout=5)
                    exit_code = 137
                    break

                if elapsed >= timeout_s:
                    status = "TIMEOUT"
                    reason = f"wall-clock limit {timeout_s:.2f}s exceeded"
                    _kill_process_group(pgid)
                    proc.wait(timeout=5)
                    exit_code = 124
                    break

                time.sleep(POLL_INTERVAL_S)
        finally:
            if proc.poll() is None:
                _kill_process_group(pgid)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass

    duration_s = round(time.monotonic() - start_mono, 3)
    report = {
        "schema": "ghost-deck.lab.run_report.v1",
        "run_id": run_id,
        "script": abs_script,
        "args": list(script_args),
        "started_ts": round(start_wall, 3),
        "duration_s": duration_s,
        "timeout_s": timeout_s,
        "max_rss_mb": max_rss_mb,
        "peak_rss_mb": round(peak_rss_kb / 1024.0, 2),
        "status": status,
        "reason": reason,
        "exit_code": exit_code,
        "artifacts": {
            "report": report_path,
            "stdout": stdout_path,
            "stderr": stderr_path,
        },
    }

    with open(report_path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2, sort_keys=True)
        fh.write("\n")

    return report


def main(argv=None):
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if "--" in raw_argv:
        split_idx = raw_argv.index("--")
        runner_argv = raw_argv[:split_idx]
        script_args = raw_argv[split_idx + 1:]
    else:
        runner_argv = raw_argv
        script_args = []

    parser = argparse.ArgumentParser(
        description="Run an isolated Ghost Deck lab spike with timeout and RSS caps. "
        "Pass spike arguments after '--'."
    )
    parser.add_argument(
        "script",
        help="Path to a Python spike script inside deck/lab/.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help=f"Wall-clock timeout in seconds (default: {DEFAULT_TIMEOUT_S}).",
    )
    parser.add_argument(
        "--max-rss-mb",
        type=float,
        default=DEFAULT_MAX_RSS_MB,
        help=f"RSS ceiling in MiB (default: {DEFAULT_MAX_RSS_MB}, max: {HARD_MAX_RSS_MB:.0f}).",
    )
    parser.add_argument(
        "--state-dir",
        default=DEFAULT_STATE_DIR,
        help="Directory for lab run artifacts (default: deck/lab/state/).",
    )
    args = parser.parse_args(runner_argv)

    try:
        report = run_spike(
            script_path=args.script,
            script_args=script_args,
            timeout_s=args.timeout,
            max_rss_mb=args.max_rss_mb,
            state_dir=args.state_dir,
        )
    except (ValueError, FileNotFoundError, PermissionError) as exc:
        sys.stderr.write(f"lab_runner error: {exc}\n")
        return 2

    sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return 0 if report["status"] == "OK" else (report["exit_code"] or 1)


if __name__ == "__main__":
    raise SystemExit(main())
