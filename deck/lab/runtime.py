#!/usr/bin/env python3
"""Shared offline-first runtime, checksum, procfs, thermal, and resource-guard utilities.

Targets TB-X704V (MSM8953 Cortex-A53 ARM64 NEON, Ubuntu 22.04.5 chroot) using
Python standard library only so lab runners add zero third-party dependencies.
"""

import glob
import hashlib
import os
import resource
import signal
import subprocess
import time

try:
    from . import (
        DEFAULT_MAX_RSS_MB,
        DEFAULT_NICE,
        DEFAULT_THREADS,
        DEFAULT_TIMEOUT_S,
        MAX_THREADS,
        MIN_THREADS,
    )
except ImportError:  # pragma: no cover - direct script execution fallback
    DEFAULT_MAX_RSS_MB = 150.0
    DEFAULT_NICE = 10
    DEFAULT_THREADS = 2
    DEFAULT_TIMEOUT_S = 60.0
    MAX_THREADS = 4
    MIN_THREADS = 2

PIPELINE_PROCS = ("deck_server", "rf_collector", "rf_watchdog", "lte_watch", "qcsuper")


def clamp_threads(threads, min_threads=MIN_THREADS, max_threads=MAX_THREADS):
    """Pin CPU worker thread count into the safe ARM64 budget [2, 4]."""
    try:
        val = int(threads)
    except (TypeError, ValueError):
        val = DEFAULT_THREADS
    return max(min_threads, min(max_threads, val))


def offline_env(threads=DEFAULT_THREADS, extra=None):
    """Build an offline-first subprocess environment with pinned CPU threads."""
    pinned = str(clamp_threads(threads))
    env = dict(os.environ)
    for key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        env.pop(key, None)
    env.update(
        {
            "NO_PROXY": "*",
            "no_proxy": "*",
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "OMP_NUM_THREADS": pinned,
            "OPENBLAS_NUM_THREADS": pinned,
            "MKL_NUM_THREADS": pinned,
            "NUMEXPR_NUM_THREADS": pinned,
            "GGML_NUM_THREADS": pinned,
        }
    )
    if extra:
        env.update({str(k): str(v) for k, v in extra.items()})
    return env


def apply_nice(nice_value=DEFAULT_NICE):
    """Best-effort nice priority adjustment for the current process."""
    try:
        target = max(0, min(19, int(nice_value)))
        cur = os.nice(0)
        if target > cur:
            os.nice(target - cur)
        return os.nice(0)
    except OSError:
        return None


def sha256_file(path, chunk_size=1024 * 1024):
    """Compute hex SHA-256 digest of a local file without loading it all into RAM."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def load_checksum_manifest(manifest_path):
    """Parse a sha256sum-style manifest file mapping filename -> lowercase hex sha256."""
    entries = {}
    if not manifest_path or not os.path.isfile(manifest_path):
        return entries
    with open(manifest_path, "r", encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(None, 1)
            if len(parts) != 2:
                continue
            digest = parts[0].strip().lower()
            name = parts[1].strip().lstrip("*")
            if len(digest) == 64 and all(c in "0123456789abcdef" for c in digest):
                entries[name] = digest
                entries[os.path.basename(name)] = digest
    return entries


def verify_file_sha256(file_path, expected_sha256=None, manifest_path=None):
    """Verify a local file's SHA-256 against an explicit digest or local manifest.

    Returns a dict: {verified, actual_sha256, expected_sha256, reason}.
    """
    if not file_path or not os.path.isfile(file_path):
        return {
            "verified": False,
            "actual_sha256": None,
            "expected_sha256": expected_sha256.lower() if expected_sha256 else None,
            "reason": f"file not found: {file_path}",
        }

    expected = (expected_sha256 or "").strip().lower() or None
    if expected is None and manifest_path:
        manifest = load_checksum_manifest(manifest_path)
        expected = manifest.get(file_path) or manifest.get(os.path.basename(file_path))

    if not expected:
        return {
            "verified": False,
            "actual_sha256": None,
            "expected_sha256": None,
            "reason": "SHA-256 checksum missing (provide --model-sha256 or checksums.sha256 entry)",
        }

    actual = sha256_file(file_path)
    if actual != expected:
        return {
            "verified": False,
            "actual_sha256": actual,
            "expected_sha256": expected,
            "reason": f"SHA-256 mismatch (expected {expected[:12]}..., got {actual[:12]}...)",
        }

    return {
        "verified": True,
        "actual_sha256": actual,
        "expected_sha256": expected,
        "reason": "ok",
    }


def _read_single_pid_rss_kb(pid, proc_root="/proc"):
    """Read VmRSS in kB from /proc/<pid>/status (matching deck/soak_sample.py)."""
    status_path = os.path.join(proc_root, str(pid), "status")
    try:
        with open(status_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1])
    except (OSError, ValueError):
        return 0
    return 0


def _collect_descendant_pids(root_pid, proc_root="/proc"):
    """Collect root_pid plus any live child/descendant PIDs via /proc/<pid>/task/*/children."""
    seen = {int(root_pid)}
    queue = [int(root_pid)]
    while queue:
        cur = queue.pop(0)
        pattern = os.path.join(proc_root, str(cur), "task", "*", "children")
        for cpath in glob.glob(pattern):
            try:
                with open(cpath, "r", encoding="utf-8", errors="replace") as fh:
                    for tok in fh.read().split():
                        cpid = int(tok)
                        if cpid not in seen:
                            seen.add(cpid)
                            queue.append(cpid)
            except (OSError, ValueError):
                continue
    return seen


def read_proc_rss_kb(pid, include_children=True, proc_root="/proc"):
    """Return total VmRSS in kB for pid (and optionally its descendants)."""
    pids = _collect_descendant_pids(pid, proc_root=proc_root) if include_children else {int(pid)}
    total = 0
    for p in pids:
        total += _read_single_pid_rss_kb(p, proc_root=proc_root)
    return total


def read_pipeline_rss_kb(extra_pids=None, proc_root="/proc"):
    """Sample total VmRSS in kB across production Ghost Deck daemons + optional extra PIDs."""
    counted = set()
    total = 0
    for cmd_path in glob.glob(os.path.join(proc_root, "[0-9]*", "cmdline")):
        try:
            with open(cmd_path, "r", encoding="utf-8", errors="replace") as fh:
                cmdline = fh.read().replace("\0", " ")
        except OSError:
            continue
        if not any(pat in cmdline for pat in PIPELINE_PROCS):
            continue
        parts = cmd_path.split(os.sep)
        try:
            pid = int(parts[-2])
        except (IndexError, ValueError):
            continue
        if pid not in counted:
            counted.add(pid)
            total += _read_single_pid_rss_kb(pid, proc_root=proc_root)

    if extra_pids:
        for pid in extra_pids:
            for p in _collect_descendant_pids(pid, proc_root=proc_root):
                if p not in counted:
                    counted.add(p)
                    total += _read_single_pid_rss_kb(p, proc_root=proc_root)
    return total


def read_mem_available_mb(meminfo_path="/proc/meminfo"):
    """Read MemAvailable in MiB from /proc/meminfo (matching deck/soak_sample.py)."""
    try:
        with open(meminfo_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return round(int(parts[1]) / 1024.0, 2)
    except (OSError, ValueError):
        return None
    return None


def read_thermal_zones(thermal_root="/sys/class/thermal"):
    """Read CPU/SoC temperatures from /sys/class/thermal/thermal_zone*.

    Returns a dict: {status, zones, max_temp_c}. Temperatures are normalized to
    degrees Celsius (millidegrees >= 1000 divided by 1000.0).
    """
    zones = []
    if not thermal_root or not os.path.isdir(thermal_root):
        return {"status": "UNAVAILABLE", "zones": [], "max_temp_c": None}

    for zdir in sorted(glob.glob(os.path.join(thermal_root, "thermal_zone*"))):
        temp_file = os.path.join(zdir, "temp")
        type_file = os.path.join(zdir, "type")
        try:
            with open(temp_file, "r", encoding="utf-8", errors="replace") as fh:
                raw_val = float(fh.read().strip())
        except (OSError, ValueError):
            continue
        # Linux thermal_zone temp is normally millidegrees C; filter bogus negative readings
        if raw_val < -40000:
            continue
        temp_c = raw_val / 1000.0 if abs(raw_val) >= 1000.0 else raw_val
        if temp_c < -40.0 or temp_c > 150.0:
            continue
        ztype = os.path.basename(zdir)
        try:
            with open(type_file, "r", encoding="utf-8", errors="replace") as fh:
                ztype = fh.read().strip() or ztype
        except OSError:
            pass
        zones.append({"zone": os.path.basename(zdir), "type": ztype, "temp_c": round(temp_c, 2)})

    if not zones:
        return {"status": "UNAVAILABLE", "zones": [], "max_temp_c": None}

    max_temp = max(z["temp_c"] for z in zones)
    return {"status": "OK", "zones": zones, "max_temp_c": round(max_temp, 2)}


def _terminate_process_group(pgid, grace_s=1.0):
    """Cleanly terminate a subprocess group (SIGTERM, then SIGKILL if still alive)."""
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except OSError:
            return
        time.sleep(0.05)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass


def run_guarded_subprocess(
    cmd,
    *,
    max_rss_mb=DEFAULT_MAX_RSS_MB,
    timeout_s=DEFAULT_TIMEOUT_S,
    nice_value=DEFAULT_NICE,
    threads=DEFAULT_THREADS,
    poll_interval_s=0.05,
    env=None,
    cwd=None,
):
    """Execute a subprocess with pinned threads, nice priority, hard RSS cap, and timeout.

    Monitors VmRSS via /proc/<pid>/status and cleanly terminates the process group
    on RSS overrun or timeout so production daemons never starve.
    """
    pinned_threads = clamp_threads(threads)
    target_nice = max(0, min(19, int(nice_value)))
    max_rss_kb = int(float(max_rss_mb) * 1024)
    proc_env = offline_env(threads=pinned_threads, extra=env)

    def _preexec():
        try:
            os.setsid()
        except OSError:
            pass
        try:
            os.nice(target_nice)
        except OSError:
            pass
        try:
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        except (OSError, ValueError):
            pass

    t0 = time.monotonic()
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=proc_env,
        cwd=cwd,
        preexec_fn=_preexec,
    )

    peak_rss_kb = 0
    rss_limit_exceeded = False
    timed_out = False

    try:
        while proc.poll() is None:
            rss_kb = read_proc_rss_kb(proc.pid, include_children=True)
            if rss_kb > peak_rss_kb:
                peak_rss_kb = rss_kb
            if max_rss_kb > 0 and rss_kb > max_rss_kb:
                rss_limit_exceeded = True
                _terminate_process_group(proc.pid)
                break
            if timeout_s is not None and (time.monotonic() - t0) >= float(timeout_s):
                timed_out = True
                _terminate_process_group(proc.pid)
                break
            time.sleep(poll_interval_s)

        stdout_bytes, stderr_bytes = proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        _terminate_process_group(proc.pid, grace_s=0.2)
        stdout_bytes, stderr_bytes = proc.communicate()
    finally:
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()

    wall_clock_ms = round((time.monotonic() - t0) * 1000.0, 2)
    returncode = proc.returncode

    if rss_limit_exceeded:
        status = "RSS_LIMIT_EXCEEDED"
    elif timed_out:
        status = "TIMEOUT"
    elif returncode == 0:
        status = "OK"
    else:
        status = "ERROR"

    return {
        "status": status,
        "returncode": returncode,
        "stdout": stdout_bytes.decode("utf-8", "replace"),
        "stderr": stderr_bytes.decode("utf-8", "replace"),
        "wall_clock_ms": wall_clock_ms,
        "peak_rss_kb": peak_rss_kb,
        "peak_rss_mb": round(peak_rss_kb / 1024.0, 2),
        "rss_limit_mb": float(max_rss_mb),
        "rss_limit_exceeded": rss_limit_exceeded,
        "timed_out": timed_out,
        "threads": pinned_threads,
        "nice": target_nice,
        "network_calls": 0,
    }
