#!/usr/bin/env python3
"""Unified external lab soak orchestrator and graduation gate evaluator.

Wraps the four isolated Ghost Deck lab probes under ``deck/lab/``:
- ``gnss_probe`` (20-minute soak -> ``latest_soak.json`` for Gate 2)
- ``net_mesh_probe`` (30-minute persistent ``wg-lab0`` + HTB soak with ``netd`` drift polling)
- ``modem_ctrl_probe`` (30-minute periodic polling with ``rild``/``qmuxd`` & ``/dev/diag`` tracking)
- ``standalone_diag_probe`` (30-minute untethered DIAG soak with ``EIO``/``EINVAL`` log scanning)

Guardrails:
- OFFLINE-FIRST: Python 3 standard library only; zero external dependencies.
- NON-INTERFERING: Respects each probe's opt-in environment variable and
  exclusive lockfile without bypassing safety guards.
- SELF-HEALING: ``SIGINT``/``SIGTERM`` cleanly terminates child probe process
  groups while preserving each probe's teardown guarantees.
- CONFINED TO ``deck/lab/``: Writes atomic JSON reports via ``deck/lab/runtime.py``.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

if __package__ in (None, ""):  # pragma: no cover - direct script execution inside chroot
    _lab_dir = Path(__file__).resolve().parent
    _repo_root = _lab_dir.parent.parent
    if str(_repo_root) not in sys.path:
        sys.path.insert(0, str(_repo_root))

from deck.lab.gates import (
    DEFAULT_PRODUCTION_RESTART_PROCESSES,
    DEFAULT_RSS_BUDGET_MB,
    as_finite_number,
    as_non_negative_int,
    assemble_gate_report,
    evaluate_soak_gate,
)
from deck.lab.gnss_probe import (
    DEFAULT_SOAK_REPORT_PATH as GNSS_DEFAULT_SOAK_PATH,
    ENV_OPT_IN as GNSS_ENV_OPT_IN,
    LAB_PROC_PATTERNS as GNSS_LAB_PATTERNS,
    PRODUCTION_PROC_PATTERNS as DEFAULT_PRODUCTION_PROC_PATTERNS,
)
from deck.lab.gnss_probe import gates as gnss_gates
from deck.lab.modem_ctrl_probe import (
    ENV_OPT_IN as MODEM_ENV_OPT_IN,
    GRADUATION_CRITERIA as MODEM_GRADUATION_CRITERIA,
)
from deck.lab.net_mesh_probe import (
    DEFAULT_WG_IFACE,
    ENV_OPT_IN as NET_MESH_ENV_OPT_IN,
    GRADUATION_CRITERIA as NET_MESH_GRADUATION_CRITERIA,
    MAX_SOAK_DURATION_S as NET_MESH_MAX_SOAK_DURATION_S,
)
from deck.lab.runtime import (
    JSON_LOAD_MISSING,
    JSON_LOAD_OK,
    lab_runtime_dir,
    load_json_opt,
    load_json_with_status,
    measure_pipeline_rss_mb,
    utc_iso,
    write_json_atomic,
)
from deck.lab.standalone_diag_probe import (
    DEFAULT_DIAG_PATH,
    ENV_OPT_IN as STANDALONE_DIAG_ENV_OPT_IN,
    GRADUATION_CRITERIA as STANDALONE_DIAG_GRADUATION_CRITERIA,
)

LAB_DIR = Path(__file__).resolve().parent

SUPPORTED_MODULES: Tuple[str, ...] = (
    "gnss_probe",
    "net_mesh_probe",
    "modem_ctrl_probe",
    "standalone_diag_probe",
)

DEFAULT_DURATION_MINUTES: Dict[str, float] = {
    "gnss_probe": 20.0,
    "net_mesh_probe": float(NET_MESH_GRADUATION_CRITERIA["soak_test_minutes"]),
    "modem_ctrl_probe": float(MODEM_GRADUATION_CRITERIA["min_periodic_polling_minutes"]),
    "standalone_diag_probe": float(
        STANDALONE_DIAG_GRADUATION_CRITERIA["min_untethered_capture_minutes"]
    ),
}

DEFAULT_INTERVAL_SEC = 30.0
DEFAULT_SIGNAL_GRACE_SEC = 5.0
_MAX_REPORTED_OOM_EVENTS = 20
_MAX_REPORTED_EIO_EXCERPTS = 20
_MAX_RECORDED_SAMPLES = 240

MODULE_OPT_IN_ENV: Dict[str, str] = {
    "gnss_probe": GNSS_ENV_OPT_IN,
    "net_mesh_probe": NET_MESH_ENV_OPT_IN,
    "modem_ctrl_probe": MODEM_ENV_OPT_IN,
    "standalone_diag_probe": STANDALONE_DIAG_ENV_OPT_IN,
}

MODULE_REPORT_FILENAMES: Dict[str, str] = {
    "gnss_probe": "latest_probe.json",
    "net_mesh_probe": "net_mesh_probe_report.json",
    "modem_ctrl_probe": "modem_ctrl_lab_report.json",
    "standalone_diag_probe": "diag_lab_report.json",
}

MODULE_LAB_PROC_PATTERNS: Dict[str, Tuple[str, ...]] = {
    "gnss_probe": tuple(GNSS_LAB_PATTERNS),
    "net_mesh_probe": (
        "net_mesh_probe/probe.py",
        "net_mesh_probe.probe",
        "net_mesh_probe/peer_server.py",
        "net_mesh_probe/teardown.py",
    ),
    "modem_ctrl_probe": (
        "modem_ctrl_probe/probe.py",
        "modem_ctrl_probe.probe",
    ),
    "standalone_diag_probe": (
        "standalone_diag_probe.py",
        "standalone_diag_probe",
        "adb_bridge_lab",
        "adb_bridge",
        "qcsuper.py",
    ),
}

MODEM_TRACKED_DAEMONS: Tuple[str, ...] = ("rild", "qmuxd")

_OOM_RE = re.compile(r"(out of memory|oom-killer|killed process)", re.IGNORECASE)
_EIO_EINVAL_RE = re.compile(
    r"(\bEIO\b|\bEINVAL\b|errno\s*[=:]\s*(?:5|22)\b|Input/output error|Invalid argument)",
    re.IGNORECASE,
)

CommandRunner = Callable[[Sequence[str], float], Tuple[int, str, str]]
PopenFactory = Callable[..., subprocess.Popen]
RssMeasureFn = Callable[..., Tuple[float, Dict[str, float]]]
OomCheckFn = Callable[[], Dict[str, Any]]


def default_run_command(cmd: Sequence[str], timeout: float = 5.0) -> Tuple[int, str, str]:
    """Execute a short-lived read-only command and return ``(rc, stdout, stderr)``."""
    try:
        proc = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout}s"
    except OSError as exc:
        return 126, "", str(exc)


def check_dmesg_oom(
    run_cmd: CommandRunner = default_run_command,
) -> Dict[str, Any]:
    """Scan ``dmesg`` output for kernel OOM killer messages."""
    rc, stdout, _ = run_cmd(["dmesg"], 3.0)
    if rc != 0:
        return {"accessible": False, "oom_events": [], "oom_count": 0}
    hits = [line.strip() for line in stdout.splitlines() if _OOM_RE.search(line)]
    return {"accessible": True, "oom_events": hits, "oom_count": len(hits)}


def diff_oom_events(
    oom_pre: Mapping[str, Any],
    oom_post: Mapping[str, Any],
) -> Tuple[bool, int, List[str]]:
    """Compute new OOM events between pre-soak and post-soak ``dmesg`` snapshots."""
    dmesg_accessible = bool(oom_pre.get("accessible")) and bool(oom_post.get("accessible"))
    if not dmesg_accessible:
        return False, 0, []

    pre_events = [str(e) for e in (oom_pre.get("oom_events") or [])]
    post_events = [str(e) for e in (oom_post.get("oom_events") or [])]
    pre_count = (
        int(oom_pre["oom_count"])
        if oom_pre.get("oom_count") is not None
        else len(pre_events)
    )
    post_count = (
        int(oom_post["oom_count"])
        if oom_post.get("oom_count") is not None
        else len(post_events)
    )

    remaining = Counter(pre_events)
    new_all: List[str] = []
    for event in post_events:
        if remaining[event] > 0:
            remaining[event] -= 1
        else:
            new_all.append(event)

    count_delta = max(0, post_count - pre_count)
    new_count = max(len(new_all), count_delta)
    return True, new_count, (new_all[-_MAX_REPORTED_OOM_EVENTS:] if new_all else [])


def scan_proc_pids(
    proc_root: str,
    process_names: Sequence[str],
) -> Dict[str, Set[int]]:
    """Scan ``proc_root`` for PIDs matching each name in ``process_names``."""
    result: Dict[str, Set[int]] = {name: set() for name in process_names}
    if not process_names or not os.path.isdir(proc_root):
        return result

    try:
        entries = os.listdir(proc_root)
    except OSError:
        return result

    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        pdir = os.path.join(proc_root, entry)

        comm = ""
        try:
            with open(os.path.join(pdir, "comm"), "r", encoding="utf-8", errors="replace") as fh:
                comm = fh.read().strip()
        except OSError:
            pass

        cmdline = ""
        argv: List[str] = []
        try:
            with open(os.path.join(pdir, "cmdline"), "rb") as fh:
                raw = fh.read()
            argv = [tok.decode("utf-8", "replace") for tok in raw.split(b"\0") if tok]
            cmdline = " ".join(argv)
        except OSError:
            pass

        basenames = {os.path.basename(tok) for tok in argv if tok}
        if comm:
            basenames.add(comm)

        for name in process_names:
            if name in basenames or (cmdline and name in cmdline):
                result[name].add(pid)

    return result


class DaemonPidTracker:
    """Tracks per-daemon PIDs across soak samples to detect restarts and deaths."""

    def __init__(self, tracked_processes: Sequence[str]) -> None:
        self.tracked_processes: Tuple[str, ...] = tuple(tracked_processes)
        self.prev_pids: Dict[str, Set[int]] = {p: set() for p in self.tracked_processes}
        self.ever_seen: Dict[str, bool] = {p: False for p in self.tracked_processes}
        self.pending_disappearances: Dict[str, int] = {
            p: 0 for p in self.tracked_processes
        }
        self.pending_spawn_pids: Dict[str, Set[int]] = {
            p: set() for p in self.tracked_processes
        }
        self.restarts: Dict[str, int] = {p: 0 for p in self.tracked_processes}

    def update(self, cur_pids: Mapping[str, Set[int]]) -> Dict[str, List[int]]:
        """Record a new PID snapshot and update restart counters."""
        snapshot: Dict[str, List[int]] = {}
        for proc in self.tracked_processes:
            current = set(cur_pids.get(proc) or set())
            snapshot[proc] = sorted(current)
            if not self.ever_seen[proc]:
                if current:
                    self.ever_seen[proc] = True
                self.prev_pids[proc] = current
                continue

            added = current - self.prev_pids[proc]
            removed = self.prev_pids[proc] - current
            self.prev_pids[proc] = current

            transient_exits = removed & self.pending_spawn_pids[proc]
            if transient_exits:
                self.pending_spawn_pids[proc] -= transient_exits
                removed = removed - transient_exits

            direct = min(len(added), len(removed))
            if direct:
                self.restarts[proc] += direct
            unmatched_added = sorted(added)[direct:]
            rem_removed = len(removed) - direct

            if unmatched_added:
                closed = min(len(unmatched_added), self.pending_disappearances[proc])
                if closed:
                    self.restarts[proc] += closed
                    self.pending_disappearances[proc] -= closed
                    unmatched_added = unmatched_added[closed:]
                if unmatched_added:
                    self.pending_spawn_pids[proc].update(unmatched_added)

            if rem_removed:
                closed = min(rem_removed, len(self.pending_spawn_pids[proc]))
                if closed:
                    self.restarts[proc] += closed
                    for pid in sorted(self.pending_spawn_pids[proc])[:closed]:
                        self.pending_spawn_pids[proc].remove(pid)
                    rem_removed -= closed
                if rem_removed:
                    self.pending_disappearances[proc] += rem_removed
        return snapshot

    @property
    def restarted_processes(self) -> List[str]:
        return [p for p in self.tracked_processes if self.restarts[p] > 0]

    @property
    def dead_processes(self) -> List[str]:
        return [
            p
            for p in self.tracked_processes
            if self.ever_seen[p]
            and (not self.prev_pids[p] or self.pending_disappearances[p] > 0)
        ]

    @property
    def total_restarts(self) -> int:
        return sum(self.restarts.values())


def find_diag_fd_holders(
    diag_path: str = DEFAULT_DIAG_PATH,
    proc_root: str = "/proc",
    self_pid: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Scan ``proc_root/<pid>/fd`` for processes holding ``diag_path`` open."""
    if not os.path.isdir(proc_root):
        return []

    my_pid = os.getpid() if self_pid is None else self_pid
    targets = {diag_path}
    try:
        targets.add(os.path.realpath(diag_path))
    except OSError:
        pass

    holders: List[Dict[str, Any]] = []
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return holders

    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == my_pid:
            continue
        fd_dir = os.path.join(proc_root, entry, "fd")
        try:
            fd_names = os.listdir(fd_dir)
        except OSError:
            continue

        matched = False
        for fd_name in fd_names:
            try:
                link = os.readlink(os.path.join(fd_dir, fd_name))
            except OSError:
                continue
            normalized = link[:-10] if link.endswith(" (deleted)") else link
            if link in targets or normalized in targets:
                matched = True
                break
        if not matched:
            continue

        comm = ""
        try:
            with open(os.path.join(proc_root, entry, "comm"), "r", encoding="utf-8", errors="replace") as fh:
                comm = fh.read().strip()
        except OSError:
            pass
        cmdline = ""
        try:
            with open(os.path.join(proc_root, entry, "cmdline"), "rb") as fh:
                raw = fh.read()
            cmdline = " ".join(
                tok.decode("utf-8", "replace") for tok in raw.split(b"\0") if tok
            )
        except OSError:
            pass
        holders.append({"pid": pid, "comm": comm, "cmdline": cmdline})

    holders.sort(key=lambda item: int(item["pid"]))
    return holders


def sample_combined_rss(
    proc_root: str,
    lab_patterns: Sequence[str],
    rss_fn: RssMeasureFn = measure_pipeline_rss_mb,
) -> Dict[str, Any]:
    """Sample combined production + lab RSS via ``measure_pipeline_rss_mb``."""
    all_patterns = tuple(DEFAULT_PRODUCTION_PROC_PATTERNS) + tuple(lab_patterns)
    total_mb, per_proc = rss_fn(proc_root=proc_root, patterns=all_patterns)
    lab_mb = 0.0
    prod_mb = 0.0
    for label, mb in per_proc.items():
        if any(pat in label for pat in lab_patterns):
            lab_mb += float(mb)
        else:
            prod_mb += float(mb)
    return {
        "ts": utc_iso(),
        "total_rss_mb": round(float(total_mb), 2),
        "lab_rss_mb": round(lab_mb, 2),
        "production_rss_mb": round(prod_mb, 2),
        "process_count": len(per_proc),
    }


def snapshot_net_mesh_state(
    wg_iface: str,
    run_cmd: CommandRunner = default_run_command,
) -> Dict[str, Any]:
    """Poll ``ip route show`` and ``tc qdisc show dev <wg_iface>`` for netd resets."""
    route_rc, route_out, route_err = run_cmd(["ip", "route", "show"], 5.0)
    qdisc_rc, qdisc_out, qdisc_err = run_cmd(
        ["tc", "qdisc", "show", "dev", wg_iface], 5.0
    )

    route_lines = [
        line.strip()
        for line in route_out.splitlines()
        if f"dev {wg_iface}" in line or line.strip().endswith(f"dev {wg_iface}")
    ]
    qdisc_lines = [line.strip() for line in qdisc_out.splitlines() if line.strip()]
    has_route = route_rc == 0 and bool(route_lines)
    has_htb_qdisc = qdisc_rc == 0 and any(
        "qdisc htb" in line.lower() for line in qdisc_lines
    )

    return {
        "ts": utc_iso(),
        "wg_iface": wg_iface,
        "route_rc": route_rc,
        "qdisc_rc": qdisc_rc,
        "has_route": has_route,
        "has_htb_qdisc": has_htb_qdisc,
        "route_lines": route_lines,
        "qdisc_lines": qdisc_lines,
        "route_error": route_err.strip()[:200] if route_rc != 0 else "",
        "qdisc_error": qdisc_err.strip()[:200] if qdisc_rc != 0 else "",
    }


def scan_logs_for_eio_einval(
    log_dirs: Sequence[Path],
    extra_paths: Sequence[Optional[str]] = (),
) -> Dict[str, Any]:
    """Scan ``adb_bridge*.log`` and ``qcsuper_*.log`` files for ``EIO`` / ``EINVAL``."""
    candidate_paths: List[Path] = []
    seen_real: Set[str] = set()

    def _add_path(p: Path) -> None:
        if p.is_symlink() or not p.is_file():
            return
        try:
            rp = os.path.realpath(str(p))
        except OSError:
            rp = str(p)
        if rp in seen_real:
            return
        seen_real.add(rp)
        candidate_paths.append(p)

    for raw in extra_paths:
        if raw:
            _add_path(Path(raw))

    for directory in log_dirs:
        if not directory.is_dir():
            continue
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            continue
        for name in names:
            if (name.startswith("adb_bridge") or name.startswith("qcsuper_")) and name.endswith(".log"):
                _add_path(directory / name)

    error_count = 0
    matches: List[str] = []
    files_scanned: List[str] = []
    for path in candidate_paths:
        files_scanned.append(str(path))
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                for line_no, line in enumerate(fh, start=1):
                    if _EIO_EINVAL_RE.search(line):
                        error_count += 1
                        if len(matches) < _MAX_REPORTED_EIO_EXCERPTS:
                            matches.append(
                                f"{path.name}:{line_no}: {line.strip()[:200]}"
                            )
        except OSError:
            continue

    return {
        "error_count": error_count,
        "files_scanned": files_scanned,
        "matches": matches,
    }


def _close_proc_streams(proc: subprocess.Popen) -> None:
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def terminate_process_group(
    proc: Optional[subprocess.Popen],
    grace_seconds: float = DEFAULT_SIGNAL_GRACE_SEC,
) -> None:
    """Send ``SIGTERM`` to a child probe process group, waiting before ``SIGKILL``."""
    if proc is None:
        return
    if proc.poll() is not None:
        _close_proc_streams(proc)
        return

    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = None

    try:
        if pgid is not None and pgid != os.getpgrp():
            os.killpg(pgid, signal.SIGTERM)
        else:
            proc.terminate()
    except OSError:
        pass

    deadline = time.monotonic() + max(0.0, grace_seconds)
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            _close_proc_streams(proc)
            return
        time.sleep(0.05)

    try:
        if pgid is not None and pgid != os.getpgrp():
            os.killpg(pgid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        pass

    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass
    _close_proc_streams(proc)


@dataclasses.dataclass
class SoakConfig:
    """Configuration for a single module soak run."""

    module: str
    duration_minutes: Optional[float] = None
    interval_sec: float = DEFAULT_INTERVAL_SEC
    out_dir: Optional[Path] = None
    rss_budget_mb: float = DEFAULT_RSS_BUDGET_MB
    proc_root: str = "/proc"
    wg_iface: str = DEFAULT_WG_IFACE
    diag_path: str = DEFAULT_DIAG_PATH
    extra_args: Tuple[str, ...] = ()
    install_signals: bool = True
    signal_grace_sec: float = DEFAULT_SIGNAL_GRACE_SEC

    def resolved_duration_sec(self) -> float:
        mins = (
            DEFAULT_DURATION_MINUTES[self.module]
            if self.duration_minutes is None
            else float(self.duration_minutes)
        )
        return max(1.0, round(mins * 60.0, 2))

    def resolved_out_dir(self, env: Optional[Mapping[str, str]] = None) -> Path:
        if self.out_dir is not None:
            return Path(self.out_dir)
        return lab_runtime_dir(self.module, env=env)


def _probe_script_path(module: str) -> Path:
    if module == "gnss_probe":
        return LAB_DIR / "gnss_probe" / "probe.py"
    if module == "net_mesh_probe":
        return LAB_DIR / "net_mesh_probe" / "probe.py"
    if module == "modem_ctrl_probe":
        return LAB_DIR / "modem_ctrl_probe" / "probe.py"
    if module == "standalone_diag_probe":
        return LAB_DIR / "standalone_diag_probe.py"
    raise ValueError(f"unsupported module: {module!r}")


def _build_probe_command(
    config: SoakConfig,
    out_dir: Path,
    duration_s: float,
) -> List[str]:
    script = str(_probe_script_path(config.module))
    extra = list(config.extra_args)

    if config.module == "gnss_probe":
        return [
            sys.executable,
            script,
            "--capture-seconds",
            str(duration_s),
            "--out-dir",
            str(out_dir),
            "--proc-root",
            config.proc_root,
            "--json",
            *extra,
        ]
    if config.module == "net_mesh_probe":
        clamped_s = min(int(round(duration_s)), NET_MESH_MAX_SOAK_DURATION_S)
        return [
            sys.executable,
            script,
            "--stage2-active",
            "--soak-hold",
            "--duration",
            str(max(1, clamped_s)),
            "--wg-iface",
            config.wg_iface,
            "--report",
            str(out_dir / MODULE_REPORT_FILENAMES["net_mesh_probe"]),
            "--json",
            *extra,
        ]
    if config.module == "modem_ctrl_probe":
        return [
            sys.executable,
            script,
            "--report-path",
            str(out_dir / MODULE_REPORT_FILENAMES["modem_ctrl_probe"]),
            "--proc-root",
            config.proc_root,
            *extra,
        ]
    if config.module == "standalone_diag_probe":
        return [
            sys.executable,
            script,
            "--capture-seconds",
            str(duration_s),
            "--report-path",
            str(out_dir / MODULE_REPORT_FILENAMES["standalone_diag_probe"]),
            "--ring-dir",
            str(out_dir / "ring"),
            "--log-dir",
            str(out_dir / "logs"),
            *extra,
        ]
    raise ValueError(f"unsupported module: {config.module!r}")


def _sleep_interruptible(
    seconds: float,
    stop_event: threading.Event,
    sleep_fn: Callable[[float], None],
    clock_fn: Callable[[], float],
) -> None:
    if seconds <= 0.0:
        return
    if sleep_fn is not time.sleep:
        if not stop_event.is_set():
            sleep_fn(seconds)
        return
    deadline = clock_fn() + seconds
    while not stop_event.is_set():
        remaining = deadline - clock_fn()
        if remaining <= 0.0:
            break
        sleep_fn(min(0.25, remaining))


def _extract_probe_status(
    module: str,
    out_dir: Path,
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    report_path = out_dir / MODULE_REPORT_FILENAMES[module]
    data = load_json_opt(report_path)
    if not isinstance(data, dict):
        return None, None
    if module == "gnss_probe":
        return str(data.get("state") or "") or None, data
    return str(data.get("status") or "") or None, data


def run_module_soak(
    config: SoakConfig,
    *,
    env: Optional[Mapping[str, str]] = None,
    popen_fn: PopenFactory = subprocess.Popen,
    run_cmd: CommandRunner = default_run_command,
    oom_fn: Optional[OomCheckFn] = None,
    rss_fn: RssMeasureFn = measure_pipeline_rss_mb,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> Dict[str, Any]:
    """Execute a soak run for ``config.module`` and write ``latest_soak.json``."""
    if config.module not in SUPPORTED_MODULES:
        raise ValueError(
            f"unsupported module {config.module!r}; expected one of {SUPPORTED_MODULES}"
        )

    effective_env = dict(os.environ if env is None else env)
    out_dir = config.resolved_out_dir(env=effective_env)
    duration_s = config.resolved_duration_sec()
    interval_sec = max(0.0, float(config.interval_sec))
    rss_budget_mb = float(config.rss_budget_mb)
    lab_patterns = MODULE_LAB_PROC_PATTERNS[config.module]
    effective_oom_fn = oom_fn if oom_fn is not None else (lambda: check_dmesg_oom(run_cmd))

    ts_start = utc_iso()
    ts_slug = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    t0 = clock_fn()

    stop_event = threading.Event()
    active_child_lock = threading.Lock()
    active_child: List[Optional[subprocess.Popen]] = [None]
    received_signal: List[Optional[int]] = [None]

    def _set_active_child(proc: Optional[subprocess.Popen]) -> None:
        with active_child_lock:
            active_child[0] = proc

    def _terminate_active_child() -> None:
        with active_child_lock:
            proc = active_child[0]
        if proc is not None:
            terminate_process_group(proc, grace_seconds=config.signal_grace_sec)

    def _handle_signal(signum: int, _frame: Any) -> None:
        received_signal[0] = signum
        stop_event.set()

    prev_sigint = None
    prev_sigterm = None
    installed_signals = False
    if config.install_signals and threading.current_thread() is threading.main_thread():
        prev_sigint = signal.signal(signal.SIGINT, _handle_signal)
        prev_sigterm = signal.signal(signal.SIGTERM, _handle_signal)
        installed_signals = True

    oom_pre = effective_oom_fn()
    prod_tracker = DaemonPidTracker(DEFAULT_PRODUCTION_RESTART_PROCESSES)
    samples: List[Dict[str, Any]] = []
    peak_total_mb = 0.0
    peak_lab_mb = 0.0

    # Module-specific accumulators
    probe_exit_code: Optional[int] = None
    probe_invocations = 0
    netd_route_resets = 0
    netd_qdisc_resets = 0
    route_seen = False
    htb_seen = False
    shaped_p95_ms: Optional[float] = None
    modem_tracker = DaemonPidTracker(MODEM_TRACKED_DAEMONS)
    diag_baseline_pids: Optional[Set[int]] = None
    diag_interference_events = 0
    modem_verified_ticks = 0
    eio_scan: Dict[str, Any] = {"error_count": 0, "files_scanned": [], "matches": []}

    def _record_common_sample(extra: Optional[Dict[str, Any]] = None) -> None:
        nonlocal peak_total_mb, peak_lab_mb
        rss = sample_combined_rss(config.proc_root, lab_patterns, rss_fn=rss_fn)
        prod_pids = prod_tracker.update(
            scan_proc_pids(config.proc_root, DEFAULT_PRODUCTION_RESTART_PROCESSES)
        )
        peak_total_mb = max(peak_total_mb, float(rss["total_rss_mb"]))
        peak_lab_mb = max(peak_lab_mb, float(rss["lab_rss_mb"]))
        entry: Dict[str, Any] = {
            **rss,
            "tracked_pids": prod_pids,
        }
        if extra:
            entry.update(extra)
        if len(samples) < _MAX_RECORDED_SAMPLES:
            samples.append(entry)

    try:
        if config.module == "modem_ctrl_probe":
            # Periodic polling loop for 30 minutes (or configured duration_s)
            deadline = t0 + duration_s
            while not stop_event.is_set():
                # 1. Track rild & qmuxd PIDs across ticks
                modem_pids = modem_tracker.update(
                    scan_proc_pids(config.proc_root, MODEM_TRACKED_DAEMONS)
                )
                # 2. Track /dev/diag open-FD holders across ticks
                diag_holders = find_diag_fd_holders(
                    diag_path=config.diag_path,
                    proc_root=config.proc_root,
                )
                holder_pids = {int(h["pid"]) for h in diag_holders}
                if diag_baseline_pids is None:
                    diag_baseline_pids = set(holder_pids)
                elif holder_pids != diag_baseline_pids:
                    diag_interference_events += 1
                    diag_baseline_pids = set(holder_pids)

                # 3. Invoke single-shot modem_ctrl_probe CLI respecting opt-in & lockfile
                cmd = _build_probe_command(config, out_dir, duration_s)
                proc = popen_fn(
                    cmd,
                    env=effective_env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )
                _set_active_child(proc)
                probe_invocations += 1
                try:
                    while proc.poll() is None:
                        if stop_event.is_set():
                            _terminate_active_child()
                            break
                        _sleep_interruptible(0.1, stop_event, sleep_fn, clock_fn)
                    probe_exit_code = proc.poll()
                finally:
                    _close_proc_streams(proc)
                    _set_active_child(None)

                tick_status, tick_report = _extract_probe_status(config.module, out_dir)
                if tick_status == "PASS" and isinstance(tick_report, dict) and tick_report.get("verified_channels"):
                    modem_verified_ticks += 1

                _record_common_sample(
                    {
                        "modem_daemons": modem_pids,
                        "diag_holders": [h["pid"] for h in diag_holders],
                        "probe_status": tick_status,
                    }
                )

                if stop_event.is_set():
                    break
                remaining = deadline - clock_fn()
                if remaining <= 0.0:
                    break
                _sleep_interruptible(
                    min(interval_sec, remaining), stop_event, sleep_fn, clock_fn
                )
        else:
            # Continuous child probe execution: gnss_probe, net_mesh_probe, standalone_diag_probe
            cmd = _build_probe_command(config, out_dir, duration_s)
            proc = popen_fn(
                cmd,
                env=effective_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
            _set_active_child(proc)
            probe_invocations += 1
            try:
                while True:
                    if stop_event.is_set():
                        _terminate_active_child()
                        break

                    extra_sample: Dict[str, Any] = {}
                    if config.module == "net_mesh_probe":
                        net_snap = snapshot_net_mesh_state(config.wg_iface, run_cmd=run_cmd)
                        if net_snap["has_route"]:
                            route_seen = True
                        elif route_seen and proc.poll() is None:
                            netd_route_resets += 1
                        if net_snap["has_htb_qdisc"]:
                            htb_seen = True
                        elif htb_seen and proc.poll() is None:
                            netd_qdisc_resets += 1
                        extra_sample = {
                            "wg_route_present": net_snap["has_route"],
                            "wg_htb_present": net_snap["has_htb_qdisc"],
                        }

                    _record_common_sample(extra_sample)

                    if proc.poll() is not None:
                        break
                    _sleep_interruptible(
                        interval_sec if interval_sec > 0.0 else 0.1,
                        stop_event,
                        sleep_fn,
                        clock_fn,
                    )
                probe_exit_code = proc.poll()
            finally:
                if proc.poll() is None:
                    terminate_process_group(proc, grace_seconds=config.signal_grace_sec)
                else:
                    _close_proc_streams(proc)
                _set_active_child(None)
    finally:
        if installed_signals:
            signal.signal(signal.SIGINT, prev_sigint)
            signal.signal(signal.SIGTERM, prev_sigterm)

    oom_post = effective_oom_fn()
    dmesg_accessible, new_oom_count, new_oom_events = diff_oom_events(oom_pre, oom_post)

    elapsed_sec = round(max(0.0, clock_fn() - t0), 2)
    probe_status, probe_report = _extract_probe_status(config.module, out_dir)

    # Module-specific post-run extraction
    if config.module == "net_mesh_probe" and isinstance(probe_report, dict):
        stage2 = probe_report.get("stage2")
        if isinstance(stage2, dict):
            htb = stage2.get("htb_qos")
            if isinstance(htb, dict):
                shaped = htb.get("shaped")
                if isinstance(shaped, dict) and isinstance(shaped.get("rtt_ms"), dict):
                    shaped_p95_ms = as_finite_number(shaped["rtt_ms"].get("p95"))

    if config.module == "standalone_diag_probe":
        extra_logs: List[Optional[str]] = []
        if isinstance(probe_report, dict):
            bridge_log = probe_report.get("bridge_log_path")
            if isinstance(bridge_log, str) and bridge_log:
                extra_logs.append(bridge_log)
        eio_scan = scan_logs_for_eio_einval(
            [out_dir / "logs", out_dir / "ring"],
            extra_paths=extra_logs,
        )

    netd_resets = netd_route_resets + netd_qdisc_resets
    max_p95_ms = float(
        NET_MESH_GRADUATION_CRITERIA["max_control_api_p95_ms_under_bulk_load"]
    )

    fail_reasons: List[str] = []
    inconclusive_reasons: List[str] = []

    if peak_total_mb >= rss_budget_mb:
        fail_reasons.append(
            f"peak total RSS {round(peak_total_mb, 2)} MB >= {rss_budget_mb} MB budget"
        )
    if new_oom_count > 0:
        fail_reasons.append(f"{new_oom_count} new OOM event(s) detected")
    if prod_tracker.total_restarts > 0:
        fail_reasons.append(
            f"{prod_tracker.total_restarts} production daemon restart(s) detected "
            f"({', '.join(prod_tracker.restarted_processes)})"
        )
    if prod_tracker.dead_processes:
        fail_reasons.append(
            f"production daemon(s) died during soak ({', '.join(prod_tracker.dead_processes)})"
        )
    if not stop_event.is_set() and probe_exit_code not in (None, 0):
        fail_reasons.append(f"probe exited with non-zero code {probe_exit_code}")

    if config.module == "net_mesh_probe":
        if netd_resets > 0:
            fail_reasons.append(
                f"{netd_resets} netd reset(s) detected "
                f"(route={netd_route_resets}, qdisc={netd_qdisc_resets})"
            )
        if shaped_p95_ms is not None and shaped_p95_ms >= max_p95_ms:
            fail_reasons.append(
                f"shaped control API p95 {shaped_p95_ms} ms >= {max_p95_ms} ms budget"
            )
    elif config.module == "modem_ctrl_probe":
        if modem_tracker.total_restarts > 0:
            fail_reasons.append(
                f"{modem_tracker.total_restarts} rild/qmuxd restart(s) detected "
                f"({', '.join(modem_tracker.restarted_processes)})"
            )
        if modem_tracker.dead_processes:
            fail_reasons.append(
                f"modem daemon(s) died during soak ({', '.join(modem_tracker.dead_processes)})"
            )
        if diag_interference_events > 0:
            fail_reasons.append(
                f"{diag_interference_events} /dev/diag interference event(s) detected"
            )
    elif config.module == "standalone_diag_probe":
        if eio_scan["error_count"] > 0:
            fail_reasons.append(
                f"{eio_scan['error_count']} EIO/EINVAL error(s) in adb_bridge/QCSuper logs"
            )

    if not dmesg_accessible:
        inconclusive_reasons.append(
            "dmesg not accessible; cannot verify zero OOM events"
        )
    if probe_status and probe_status.startswith("STANDBY"):
        inconclusive_reasons.append(f"probe reported {probe_status}")

    if stop_event.is_set():
        status = "STOPPED"
        sig_label = f"signal {received_signal[0]}" if received_signal[0] is not None else "stop request"
        reason = f"soak interrupted by {sig_label}; child probe terminated cleanly"
    elif fail_reasons:
        status = "FAIL"
        reason = "; ".join(fail_reasons + inconclusive_reasons)
    elif inconclusive_reasons:
        status = "INCONCLUSIVE"
        reason = "; ".join(inconclusive_reasons)
    else:
        status = "PASS"
        reason = (
            f"{config.module} soak completed within RSS budget ({round(peak_total_mb, 2)} MB "
            f"< {rss_budget_mb} MB) with 0 OOM events and 0 daemon restarts"
        )

    report: Dict[str, Any] = {
        "schema_version": 1,
        "module": config.module,
        "opt_in_env": MODULE_OPT_IN_ENV[config.module],
        "opt_in_enabled": effective_env.get(MODULE_OPT_IN_ENV[config.module], "").strip() == "1",
        "ts_start": ts_start,
        "ts_end": utc_iso(),
        "status": status,
        "reason": reason,
        "rss_budget_mb": rss_budget_mb,
        "peak_total_rss_mb": round(peak_total_mb, 2),
        "peak_lab_rss_mb": round(peak_lab_mb, 2),
        "samples_count": len(samples),
        "interval_sec": interval_sec,
        "duration_nominal_sec": duration_s,
        "elapsed_sec": elapsed_sec,
        "dmesg_accessible": dmesg_accessible,
        "new_oom_count": new_oom_count,
        "new_oom_events": new_oom_events,
        "production_restarts": dict(prod_tracker.restarts),
        "restarted_processes": prod_tracker.restarted_processes,
        "dead_processes": prod_tracker.dead_processes,
        "probe_invocations": probe_invocations,
        "probe_exit_code": probe_exit_code,
        "probe_status": probe_status,
        "samples": samples,
    }

    if config.module == "net_mesh_probe":
        report.update(
            {
                "wg_iface": config.wg_iface,
                "netd_route_resets": netd_route_resets,
                "netd_qdisc_resets": netd_qdisc_resets,
                "netd_resets": netd_resets,
                "shaped_p95_ms": shaped_p95_ms,
                "max_control_api_p95_ms": max_p95_ms,
            }
        )
    elif config.module == "modem_ctrl_probe":
        report.update(
            {
                "rild_qmuxd_restarts": modem_tracker.total_restarts,
                "modem_daemon_restarts": dict(modem_tracker.restarts),
                "modem_dead_daemons": modem_tracker.dead_processes,
                "diag_interference_events": diag_interference_events,
                "verified_ticks": modem_verified_ticks,
            }
        )
    elif config.module == "standalone_diag_probe":
        report.update(
            {
                "eio_einval_errors": eio_scan["error_count"],
                "eio_einval_files_scanned": eio_scan["files_scanned"],
                "eio_einval_excerpts": eio_scan["matches"],
            }
        )

    soak_file = out_dir / f"soak_{ts_slug}.json"
    latest_file = out_dir / GNSS_DEFAULT_SOAK_PATH.name
    write_json_atomic(soak_file, report, dir_mode=0o700)
    write_json_atomic(latest_file, report, dir_mode=0o700)
    report["soak_file"] = str(soak_file)
    report["latest_file"] = str(latest_file)
    return report


# ---------------------------------------------------------------------------
# Graduation gate evaluation for all four modules (using deck/lab/gates.py)
# ---------------------------------------------------------------------------

def _evaluate_net_mesh_gates(out_dir: Path) -> Dict[str, Any]:
    report_path = out_dir / MODULE_REPORT_FILENAMES["net_mesh_probe"]
    load_res = load_json_with_status(report_path)
    max_p95_ms = float(
        NET_MESH_GRADUATION_CRITERIA["max_control_api_p95_ms_under_bulk_load"]
    )
    max_netd_resets = int(
        NET_MESH_GRADUATION_CRITERIA["max_netd_route_or_qdisc_resets"]
    )
    min_soak_sec = float(NET_MESH_GRADUATION_CRITERIA["soak_test_minutes"]) * 60.0

    if load_res.status == JSON_LOAD_MISSING:
        g1: Dict[str, Any] = {
            "gate": 1,
            "name": "stage2_wg_htb_and_p95",
            "status": "PENDING",
            "reason": f"no net_mesh_probe report found at {report_path}",
        }
    elif load_res.status != JSON_LOAD_OK or load_res.data is None:
        g1 = {
            "gate": 1,
            "name": "stage2_wg_htb_and_p95",
            "status": "FAIL",
            "reason": load_res.reason or f"invalid report at {report_path}",
        }
    else:
        data = load_res.data
        failures: List[str] = []
        if data.get("status") != "VERIFIED":
            failures.append(f"probe status={data.get('status')} (reason={data.get('reason')})")
        stage2 = data.get("stage2") if isinstance(data.get("stage2"), dict) else {}
        wg = stage2.get("wireguard") if isinstance(stage2.get("wireguard"), dict) else {}
        htb = stage2.get("htb_qos") if isinstance(stage2.get("htb_qos"), dict) else {}
        if wg.get("status") != "VERIFIED":
            failures.append(f"wireguard status={wg.get('status')}")
        if htb.get("status") != "VERIFIED":
            failures.append(f"htb_qos status={htb.get('status')}")
        shaped = htb.get("shaped") if isinstance(htb.get("shaped"), dict) else {}
        rtt_ms = shaped.get("rtt_ms") if isinstance(shaped.get("rtt_ms"), dict) else {}
        p95 = as_finite_number(rtt_ms.get("p95"))
        if p95 is None:
            failures.append("shaped control API p95 latency is missing")
        elif p95 >= max_p95_ms:
            failures.append(f"shaped control API p95 {p95} ms >= {max_p95_ms} ms budget")
        g1 = {
            "gate": 1,
            "name": "stage2_wg_htb_and_p95",
            "status": "FAIL" if failures else "PASS",
            "reason": (
                "; ".join(failures)
                if failures
                else f"Stage 2 WireGuard + HTB verified (shaped p95={p95} ms < {max_p95_ms} ms)"
            ),
            "shaped_p95_ms": p95,
        }

    g2 = evaluate_soak_gate(
        out_dir,
        gate_number=2,
        gate_name="soak_30m_netd_stability",
        min_duration_sec=min_soak_sec,
        rss_budget_mb=DEFAULT_RSS_BUDGET_MB,
        use_nominal_duration=False,
        require_positive_rss=True,
        max_production_restarts=0,
    )
    if g2["status"] != "PENDING":
        soak = load_json_opt(out_dir / "latest_soak.json") or {}
        extra_fails: List[str] = []
        netd_resets = as_non_negative_int(soak.get("netd_resets"))
        if netd_resets is None:
            extra_fails.append("netd_resets is missing or invalid in soak report")
        elif netd_resets > max_netd_resets:
            extra_fails.append(
                f"netd_resets {netd_resets} > allowed {max_netd_resets}"
            )
        soak_p95 = as_finite_number(soak.get("shaped_p95_ms"))
        if soak_p95 is not None and soak_p95 >= max_p95_ms:
            extra_fails.append(
                f"soak shaped_p95_ms {soak_p95} ms >= {max_p95_ms} ms budget"
            )
        g2["netd_resets"] = netd_resets
        g2["shaped_p95_ms"] = soak_p95
        if extra_fails:
            g2["status"] = "FAIL"
            g2["reason"] = (
                f"{g2['reason']}; {'; '.join(extra_fails)}"
                if g2.get("reason")
                else "; ".join(extra_fails)
            )

    return assemble_gate_report(
        out_dir,
        [g1, g2],
        gate4_name="production_promotion",
        ready_reason="All net_mesh_probe graduation gates passed",
        targets=list(NET_MESH_GRADUATION_CRITERIA["target_production_files"]),  # type: ignore[arg-type]
        blocked_reason="blocked until Gates 1 and 2 all PASS",
    )


def _evaluate_modem_ctrl_gates(out_dir: Path) -> Dict[str, Any]:
    report_path = out_dir / MODULE_REPORT_FILENAMES["modem_ctrl_probe"]
    load_res = load_json_with_status(report_path)
    min_soak_sec = (
        float(MODEM_GRADUATION_CRITERIA["min_periodic_polling_minutes"]) * 60.0
    )
    max_restarts = int(MODEM_GRADUATION_CRITERIA["max_rild_qmuxd_restarts"])
    max_diag_events = int(MODEM_GRADUATION_CRITERIA["max_diag_interference_events"])

    if load_res.status == JSON_LOAD_MISSING:
        g1: Dict[str, Any] = {
            "gate": 1,
            "name": "verified_live_dms_or_nas",
            "status": "PENDING",
            "reason": f"no modem_ctrl_probe report found at {report_path}",
        }
    elif load_res.status != JSON_LOAD_OK or load_res.data is None:
        g1 = {
            "gate": 1,
            "name": "verified_live_dms_or_nas",
            "status": "FAIL",
            "reason": load_res.reason or f"invalid report at {report_path}",
        }
    else:
        data = load_res.data
        verified = data.get("verified_channels")
        verified_list = verified if isinstance(verified, list) else []
        failures: List[str] = []
        if data.get("status") != "PASS":
            failures.append(f"probe status={data.get('status')}")
        if not verified_list:
            failures.append("no verified DMS/NAS or AT channels recorded")
        g1 = {
            "gate": 1,
            "name": "verified_live_dms_or_nas",
            "status": "FAIL" if failures else "PASS",
            "reason": (
                "; ".join(failures)
                if failures
                else f"verified live channel(s): {', '.join(str(c) for c in verified_list)}"
            ),
            "verified_channels": verified_list,
        }

    g2 = evaluate_soak_gate(
        out_dir,
        gate_number=2,
        gate_name="soak_30m_periodic_polling",
        min_duration_sec=min_soak_sec,
        rss_budget_mb=DEFAULT_RSS_BUDGET_MB,
        use_nominal_duration=False,
        require_positive_rss=True,
        max_production_restarts=0,
    )
    if g2["status"] != "PENDING":
        soak = load_json_opt(out_dir / "latest_soak.json") or {}
        extra_fails: List[str] = []
        rild_qmuxd_restarts = as_non_negative_int(soak.get("rild_qmuxd_restarts"))
        if rild_qmuxd_restarts is None:
            extra_fails.append("rild_qmuxd_restarts is missing or invalid in soak report")
        elif rild_qmuxd_restarts > max_restarts:
            extra_fails.append(
                f"rild_qmuxd_restarts {rild_qmuxd_restarts} > allowed {max_restarts}"
            )
        diag_events = as_non_negative_int(soak.get("diag_interference_events"))
        if diag_events is None:
            extra_fails.append(
                "diag_interference_events is missing or invalid in soak report"
            )
        elif diag_events > max_diag_events:
            extra_fails.append(
                f"diag_interference_events {diag_events} > allowed {max_diag_events}"
            )
        g2["rild_qmuxd_restarts"] = rild_qmuxd_restarts
        g2["diag_interference_events"] = diag_events
        if extra_fails:
            g2["status"] = "FAIL"
            g2["reason"] = (
                f"{g2['reason']}; {'; '.join(extra_fails)}"
                if g2.get("reason")
                else "; ".join(extra_fails)
            )

    return assemble_gate_report(
        out_dir,
        [g1, g2],
        gate4_name="production_promotion",
        ready_reason="All modem_ctrl_probe graduation gates passed",
        targets=list(MODEM_GRADUATION_CRITERIA["target_production_files"]),  # type: ignore[arg-type]
        blocked_reason="blocked until Gates 1 and 2 all PASS",
    )


def _evaluate_standalone_diag_gates(out_dir: Path) -> Dict[str, Any]:
    report_path = out_dir / MODULE_REPORT_FILENAMES["standalone_diag_probe"]
    load_res = load_json_with_status(report_path)
    min_soak_sec = (
        float(STANDALONE_DIAG_GRADUATION_CRITERIA["min_untethered_capture_minutes"])
        * 60.0
    )
    max_eio = int(STANDALONE_DIAG_GRADUATION_CRITERIA["max_eio_einval_errors"])
    rss_budget = float(STANDALONE_DIAG_GRADUATION_CRITERIA["max_rss_mb"])

    if load_res.status == JSON_LOAD_MISSING:
        g1: Dict[str, Any] = {
            "gate": 1,
            "name": "real_signal_dms_and_frames",
            "status": "PENDING",
            "reason": f"no standalone_diag_probe report found at {report_path}",
        }
    elif load_res.status != JSON_LOAD_OK or load_res.data is None:
        g1 = {
            "gate": 1,
            "name": "real_signal_dms_and_frames",
            "status": "FAIL",
            "reason": load_res.reason or f"invalid report at {report_path}",
        }
    else:
        data = load_res.data
        dms = data.get("dms_info") if isinstance(data.get("dms_info"), dict) else {}
        frames = data.get("frames") if isinstance(data.get("frames"), dict) else {}
        rrc = as_non_negative_int(frames.get("rrc_mib_0xb0c0")) or 0
        phy = as_non_negative_int(frames.get("phy_rssi_0xb112")) or 0
        failures: List[str] = []
        if data.get("status") != "PASS":
            failures.append(f"probe status={data.get('status')} (reason={data.get('reason')})")
        if dms.get("verified") is not True:
            failures.append("DMS --info handshake not verified")
        if rrc <= 0:
            failures.append("no LTE RRC MIB (0xB0C0) frames captured")
        if phy <= 0:
            failures.append("no PHY RSSI (0xB112) frames captured")
        g1 = {
            "gate": 1,
            "name": "real_signal_dms_and_frames",
            "status": "FAIL" if failures else "PASS",
            "reason": (
                "; ".join(failures)
                if failures
                else f"verified DMS + {rrc} RRC MIB and {phy} PHY RSSI frames"
            ),
            "rrc_mib_0xb0c0": rrc,
            "phy_rssi_0xb112": phy,
        }

    g2 = evaluate_soak_gate(
        out_dir,
        gate_number=2,
        gate_name="soak_30m_untethered_diag",
        min_duration_sec=min_soak_sec,
        rss_budget_mb=rss_budget,
        use_nominal_duration=False,
        require_positive_rss=True,
        max_production_restarts=0,
    )
    if g2["status"] != "PENDING":
        soak = load_json_opt(out_dir / "latest_soak.json") or {}
        extra_fails: List[str] = []
        eio_errors = as_non_negative_int(soak.get("eio_einval_errors"))
        if eio_errors is None:
            extra_fails.append("eio_einval_errors is missing or invalid in soak report")
        elif eio_errors > max_eio:
            extra_fails.append(
                f"eio_einval_errors {eio_errors} > allowed {max_eio}"
            )
        g2["eio_einval_errors"] = eio_errors
        if extra_fails:
            g2["status"] = "FAIL"
            g2["reason"] = (
                f"{g2['reason']}; {'; '.join(extra_fails)}"
                if g2.get("reason")
                else "; ".join(extra_fails)
            )

    return assemble_gate_report(
        out_dir,
        [g1, g2],
        gate4_name="production_promotion",
        ready_reason="All standalone_diag_probe graduation gates passed",
        targets=list(STANDALONE_DIAG_GRADUATION_CRITERIA["target_production_files"]),  # type: ignore[arg-type]
        blocked_reason="blocked until Gates 1 and 2 all PASS",
    )


def evaluate_module_gates(
    module: str,
    out_dir: Optional[Path] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Evaluate graduation gates for one lab module."""
    if module not in SUPPORTED_MODULES:
        raise ValueError(
            f"unsupported module {module!r}; expected one of {SUPPORTED_MODULES}"
        )
    resolved_dir = (
        Path(out_dir) if out_dir is not None else lab_runtime_dir(module, env=env)
    )
    if module == "gnss_probe":
        return gnss_gates.evaluate_all_gates(resolved_dir)
    if module == "net_mesh_probe":
        return _evaluate_net_mesh_gates(resolved_dir)
    if module == "modem_ctrl_probe":
        return _evaluate_modem_ctrl_gates(resolved_dir)
    if module == "standalone_diag_probe":
        return _evaluate_standalone_diag_gates(resolved_dir)
    raise ValueError(f"unsupported module: {module!r}")


def evaluate_all_modules(
    out_dirs: Optional[Mapping[str, Path]] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Evaluate graduation gates for all four lab modules."""
    results: Dict[str, Dict[str, Any]] = {}
    ready_modules: List[str] = []
    blocked_modules: List[str] = []
    for module in SUPPORTED_MODULES:
        override = out_dirs.get(module) if out_dirs else None
        mod_res = evaluate_module_gates(module, out_dir=override, env=env)
        results[module] = mod_res
        if mod_res.get("graduation_ready"):
            ready_modules.append(module)
        else:
            blocked_modules.append(module)

    return {
        "timestamp_utc": utc_iso(),
        "all_graduation_ready": len(blocked_modules) == 0,
        "summary": {
            "total_modules": len(SUPPORTED_MODULES),
            "ready_modules": ready_modules,
            "blocked_modules": blocked_modules,
        },
        "modules": results,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="soak_orchestrator",
        description=(
            "Unified external soak orchestrator and graduation gate evaluator "
            "for Ghost Deck lab modules."
        ),
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--module",
        choices=SUPPORTED_MODULES,
        help="Target lab module to soak-test.",
    )
    mode.add_argument(
        "--evaluate-all",
        action="store_true",
        help="Evaluate graduation gates across all four lab modules.",
    )
    parser.add_argument(
        "--duration-minutes",
        type=float,
        default=None,
        help=(
            "Soak duration in minutes (default: 20 for gnss_probe, 30 for "
            "net_mesh_probe, modem_ctrl_probe, and standalone_diag_probe)."
        ),
    )
    parser.add_argument(
        "--interval-sec",
        type=float,
        default=DEFAULT_INTERVAL_SEC,
        help=f"Polling/sampling interval in seconds (default: {DEFAULT_INTERVAL_SEC}).",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Override module output directory (or base runtime root with --evaluate-all).",
    )
    parser.add_argument(
        "--rss-budget-mb",
        type=float,
        default=DEFAULT_RSS_BUDGET_MB,
        help=f"Combined production + lab RSS budget in MiB (default: {DEFAULT_RSS_BUDGET_MB}).",
    )
    parser.add_argument(
        "--proc-root",
        default="/proc",
        help="Path to /proc filesystem root (default: /proc).",
    )
    parser.add_argument(
        "--wg-iface",
        default=DEFAULT_WG_IFACE,
        help=f"WireGuard lab interface name for net_mesh_probe (default: {DEFAULT_WG_IFACE}).",
    )
    parser.add_argument(
        "--diag-path",
        default=DEFAULT_DIAG_PATH,
        help=f"DIAG device path to monitor for modem_ctrl_probe (default: {DEFAULT_DIAG_PATH}).",
    )
    parser.add_argument(
        "--extra-arg",
        action="append",
        dest="extra_args",
        default=None,
        help="Additional CLI argument passed through to the target probe (repeatable).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON output.",
    )
    return parser


def _print_gate_report(module: str, report: Mapping[str, Any]) -> None:
    print(f"[{module}] graduation_ready={report['graduation_ready']} out_dir={report['out_dir']}")
    for gate in report.get("gates") or []:
        print(
            f"  Gate {gate['gate']} ({gate['name']}): {gate['status']} — {gate['reason']}"
        )


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.evaluate_all:
        out_dirs: Optional[Dict[str, Path]] = None
        if args.out_dir is not None:
            out_dirs = {mod: Path(args.out_dir) / mod for mod in SUPPORTED_MODULES}
        summary = evaluate_all_modules(out_dirs=out_dirs, env=env)
        if args.json:
            print(json.dumps(summary, indent=2, sort_keys=True))
        else:
            print(
                f"[SOAK-ORCHESTRATOR] all_graduation_ready={summary['all_graduation_ready']} "
                f"ready={len(summary['summary']['ready_modules'])}/{summary['summary']['total_modules']}"
            )
            for mod in SUPPORTED_MODULES:
                _print_gate_report(mod, summary["modules"][mod])
        return 0 if summary["all_graduation_ready"] else 1

    cfg = SoakConfig(
        module=str(args.module),
        duration_minutes=args.duration_minutes,
        interval_sec=float(args.interval_sec),
        out_dir=args.out_dir,
        rss_budget_mb=float(args.rss_budget_mb),
        proc_root=str(args.proc_root),
        wg_iface=str(args.wg_iface),
        diag_path=str(args.diag_path),
        extra_args=tuple(args.extra_args or ()),
    )
    soak_report = run_module_soak(cfg, env=env)
    gate_report = evaluate_module_gates(
        cfg.module,
        out_dir=cfg.resolved_out_dir(env=env),
        env=env,
    )
    combined = {
        "module": cfg.module,
        "soak": soak_report,
        "gates": gate_report,
    }
    if args.json:
        print(json.dumps(combined, indent=2, sort_keys=True))
    else:
        print(
            f"[SOAK-ORCHESTRATOR:{cfg.module}] status={soak_report['status']} "
            f"elapsed={soak_report['elapsed_sec']}s "
            f"peak_rss={soak_report['peak_total_rss_mb']}MB/{soak_report['rss_budget_mb']}MB "
            f"oom={soak_report['new_oom_count']} "
            f"latest={soak_report['latest_file']}"
        )
        _print_gate_report(cfg.module, gate_report)
    return 0 if soak_report["status"] == "PASS" else 1


__all__ = [
    "DEFAULT_DURATION_MINUTES",
    "DEFAULT_INTERVAL_SEC",
    "DEFAULT_SIGNAL_GRACE_SEC",
    "DaemonPidTracker",
    "MODEM_TRACKED_DAEMONS",
    "MODULE_LAB_PROC_PATTERNS",
    "MODULE_OPT_IN_ENV",
    "MODULE_REPORT_FILENAMES",
    "SUPPORTED_MODULES",
    "SoakConfig",
    "build_arg_parser",
    "check_dmesg_oom",
    "default_run_command",
    "diff_oom_events",
    "evaluate_all_modules",
    "evaluate_module_gates",
    "find_diag_fd_holders",
    "main",
    "run_module_soak",
    "sample_combined_rss",
    "scan_logs_for_eio_einval",
    "scan_proc_pids",
    "snapshot_net_mesh_state",
    "terminate_process_group",
]


if __name__ == "__main__":
    raise SystemExit(main())
