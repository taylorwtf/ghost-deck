"""Bounded kernel tracepoint sentinel with cpufreq/devfreq snapshots and teardown.

Monitors a curated subset of ``irq``, ``sched``, ``net``, and ``power`` kernel
tracepoints via ``debugfs`` / ``tracefs``.

Enforces:
- ZERO-MOCK: never fabricates tracepoint counts, kernel events, or sysfs
  frequencies; degrades cleanly with ``STANDBY_NO_DEBUGFS`` when tracing
  interfaces are absent or inaccessible.
- SELF-HEALING: installs ``SIGTERM``/``SIGINT`` handlers and guarantees
  disabling every tracepoint enabled by this worker in a ``finally`` block.
- Resource budgets: bounded per-poll reads, oldest-first artifact rotation
  under ``out/``, lab CPU overhead < 2.0%, combined pipeline RSS < 350 MB.
"""

from __future__ import annotations

import errno
import math
import os
import re
import select
import signal
import stat
import subprocess
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Mapping, Optional, Sequence, Union

from . import (
    CPU_OVERHEAD_BUDGET_PCT,
    CURATED_TRACEPOINTS,
    DEFAULT_ANOMALIES_PATH,
    DEFAULT_DEBUGFS_TRACING_DIR,
    DEFAULT_EVENTS_PATH,
    DEFAULT_MAX_TRACE_READ_BYTES,
    DEFAULT_OUT_CAP_BYTES,
    DEFAULT_OUT_DIR,
    DEFAULT_SOAK_REPORT_PATH,
    DEFAULT_TRACEFS_TRACING_DIR,
    RSS_BUDGET_MB,
    STATE_LIVE_SENTINEL,
    STATE_STANDBY_NO_DEBUGFS,
)
from .io_utils import (
    append_bounded_jsonl,
    compute_cpu_overhead_pct,
    measure_pipeline_rss_mb,
    open_regular_readonly,
    process_cpu_seconds,
    utc_iso,
    write_json_atomic,
)

# Matches standard Linux ftrace lines:
# "  kworker/0:1-123 [000] d..1 12345.678901: sched_switch: prev_comm=..."
_FTRACE_EVENT_RE = re.compile(r":\s+([a-zA-Z0-9_]+):")
_OOM_RE = re.compile(r"(out of memory|oom-killer|killed process)", re.IGNORECASE)
MAX_PARTIAL_LINE_BYTES = 8 * 1024  # 8 KiB cap for carry-over partial ftrace line
MIN_SCORE_WINDOW_RATIO = 0.5  # Skip rate scoring on truncated poll windows
_FATAL_TRACE_PIPE_ERRNOS = frozenset(
    {
        errno.EBUSY,
        errno.EACCES,
        errno.EPERM,
        errno.ENODEV,
        errno.ENOENT,
        errno.ELOOP,
    }
)


def _check_dmesg_oom() -> Dict[str, Any]:
    """Inspect kernel ``dmesg`` ring buffer for OOM killer entries."""
    try:
        proc = subprocess.run(
            ["dmesg"], capture_output=True, text=True, timeout=3, check=False
        )
        if proc.returncode != 0:
            return {"accessible": False, "oom_events": []}
        hits = [
            line.strip()
            for line in proc.stdout.splitlines()
            if _OOM_RE.search(line)
        ]
        return {"accessible": True, "oom_events": hits[-20:]}
    except (OSError, subprocess.SubprocessError):
        return {"accessible": False, "oom_events": []}


def _read_vmstat_oom_kill(proc_root: Union[str, Path] = "/proc") -> Optional[int]:
    """Read the ``oom_kill`` counter from ``<proc_root>/vmstat``, or ``None``."""
    vmstat_path = Path(proc_root) / "vmstat"
    try:
        text = vmstat_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "oom_kill":
            try:
                return int(parts[1])
            except ValueError:
                return None
    return None


def _lstat_opt(path: Path) -> Optional[os.stat_result]:
    try:
        return os.lstat(os.fspath(path))
    except OSError:
        return None


def _read_text_opt(path: Path) -> Optional[str]:
    try:
        with open_regular_readonly(path, errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        return None


def _write_regular_ascii(path: Path, text: str) -> None:
    """Write ASCII ``text`` to an existing regular file with symlink and FIFO guards."""
    target_str = os.fspath(path)
    pre_st = os.lstat(target_str)
    if stat.S_ISLNK(pre_st.st_mode):
        raise OSError(errno.ELOOP, "refusing symlink file", target_str)
    if not stat.S_ISREG(pre_st.st_mode):
        raise OSError(errno.EINVAL, "not a regular file", target_str)

    flags = (
        os.O_WRONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(target_str, flags)
    except OSError as exc:
        if exc.errno in (errno.EISDIR, errno.ENXIO):
            raise OSError(errno.EINVAL, "not a regular file", target_str) from exc
        raise

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", target_str)
        try:
            os.ftruncate(fd, 0)
        except OSError:
            # Virtual filesystems (tracefs/debugfs/sysfs) may reject ftruncate.
            pass
        data = text.encode("ascii")
        view = memoryview(data)
        written = 0
        while written < len(data):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError(errno.EIO, "short write", target_str)
            written += n
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _open_trace_pipe(pipe_path: Path) -> int:
    """Open ``trace_pipe`` non-blocking with ``O_NOFOLLOW`` and ``S_ISREG``/``S_ISFIFO`` checks."""
    target_str = os.fspath(pipe_path)
    pre_st = os.lstat(target_str)
    if stat.S_ISLNK(pre_st.st_mode):
        raise OSError(errno.ELOOP, "refusing symlink trace_pipe", target_str)
    if not (stat.S_ISREG(pre_st.st_mode) or stat.S_ISFIFO(pre_st.st_mode)):
        raise OSError(errno.EINVAL, "trace_pipe is not a regular file or FIFO", target_str)

    flags = (
        os.O_RDONLY
        | os.O_NONBLOCK
        | getattr(os, "O_NOFOLLOW", 0)
    )
    fd = os.open(target_str, flags)
    try:
        st = os.fstat(fd)
        if not (stat.S_ISREG(st.st_mode) or stat.S_ISFIFO(st.st_mode)):
            raise OSError(
                errno.EINVAL, "trace_pipe is not a regular file or FIFO", target_str
            )
        return fd
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def check_debugfs_mounts(
    proc_mounts_path: Union[str, Path] = "/proc/mounts",
) -> Dict[str, Any]:
    """Inspect ``/proc/mounts`` for active ``debugfs`` or ``tracefs`` mounts."""
    mounts_file = Path(proc_mounts_path)
    debugfs_mounts: List[str] = []
    tracefs_mounts: List[str] = []
    readable = mounts_file.is_file()
    if readable:
        try:
            for line in mounts_file.read_text(
                encoding="utf-8", errors="replace"
            ).splitlines():
                parts = line.split()
                if len(parts) < 3:
                    continue
                mount_point, fs_type = parts[1], parts[2]
                if fs_type == "debugfs":
                    debugfs_mounts.append(mount_point)
                elif fs_type == "tracefs":
                    tracefs_mounts.append(mount_point)
        except OSError:
            readable = False

    return {
        "proc_mounts_readable": readable,
        "debugfs_mounted": bool(debugfs_mounts),
        "tracefs_mounted": bool(tracefs_mounts),
        "debugfs_mounts": debugfs_mounts,
        "tracefs_mounts": tracefs_mounts,
    }


def resolve_tracing_dir(
    tracing_dir: Optional[Union[str, Path]] = None,
) -> Optional[Path]:
    """Return the first existing tracing root containing an ``events`` directory."""
    candidates: List[Path] = []
    if tracing_dir is not None:
        candidates.append(Path(tracing_dir))
    else:
        candidates.append(Path(DEFAULT_DEBUGFS_TRACING_DIR))
        candidates.append(Path(DEFAULT_TRACEFS_TRACING_DIR))
    for cand in candidates:
        if (cand / "events").is_dir():
            return cand
    return None


def probe_debugfs_tracing(
    tracing_dir: Optional[Union[str, Path]] = None,
    proc_mounts_path: Union[str, Path] = "/proc/mounts",
    curated: Mapping[str, Sequence[str]] = CURATED_TRACEPOINTS,
) -> Dict[str, Any]:
    """Read-only probe of ``debugfs``/``tracefs`` mount and curated tracepoint subsystems."""
    mounts = check_debugfs_mounts(proc_mounts_path=proc_mounts_path)
    resolved = resolve_tracing_dir(tracing_dir=tracing_dir)

    if resolved is None:
        return {
            "tracing_dir": str(tracing_dir or DEFAULT_DEBUGFS_TRACING_DIR),
            "events_dir_exists": False,
            "mounts": mounts,
            "available_subsystems": [],
            "curated_available": {},
            "curated_controllable_count": 0,
            "trace_readable": False,
            "trace_pipe_readable": False,
            "state": STATE_STANDBY_NO_DEBUGFS,
            "reason": "tracing_events_dir_missing",
        }

    events_dir = resolved / "events"
    try:
        subsystems = sorted(
            p.name
            for p in events_dir.iterdir()
            if p.is_dir() and not p.name.startswith(".")
        )
    except OSError:
        subsystems = []

    curated_available: Dict[str, List[Dict[str, Any]]] = {}
    controllable = 0
    for subsys, ev_names in curated.items():
        entries: List[Dict[str, Any]] = []
        for ev in ev_names:
            enable_path = events_dir / subsys / ev / "enable"
            enable_st = _lstat_opt(enable_path)
            exists = bool(enable_st is not None and stat.S_ISREG(enable_st.st_mode))
            readable = bool(exists and os.access(str(enable_path), os.R_OK))
            writable = bool(exists and os.access(str(enable_path), os.W_OK))
            if readable and writable:
                controllable += 1
            entries.append(
                {
                    "event": ev,
                    "enable_path": str(enable_path),
                    "exists": exists,
                    "readable": readable,
                    "writable": writable,
                }
            )
        curated_available[subsys] = entries

    trace_pipe_path = resolved / "trace_pipe"
    trace_pipe_st = _lstat_opt(trace_pipe_path)
    trace_pipe_readable = bool(
        trace_pipe_st is not None
        and (
            stat.S_ISREG(trace_pipe_st.st_mode)
            or stat.S_ISFIFO(trace_pipe_st.st_mode)
        )
        and os.access(str(trace_pipe_path), os.R_OK)
    )
    trace_path = resolved / "trace"
    trace_st = _lstat_opt(trace_path)
    trace_readable = bool(
        trace_st is not None
        and stat.S_ISREG(trace_st.st_mode)
        and os.access(str(trace_path), os.R_OK)
    )

    ready = controllable > 0 and trace_pipe_readable
    reason = (
        "debugfs_tracing_ready"
        if ready
        else (
            "no_controllable_curated_tracepoints"
            if controllable == 0
            else "trace_pipe_unreadable"
        )
    )
    return {
        "tracing_dir": str(resolved),
        "events_dir_exists": True,
        "mounts": mounts,
        "available_subsystems": subsystems,
        "available_subsystem_count": len(subsystems),
        "curated_available": curated_available,
        "curated_controllable_count": controllable,
        "trace_readable": trace_readable,
        "trace_pipe_readable": trace_pipe_readable,
        "state": "DEBUGFS_READY" if ready else STATE_STANDBY_NO_DEBUGFS,
        "reason": reason,
    }


def collect_cpufreq_snapshot(sys_root: Union[str, Path] = "/sys") -> Dict[str, Any]:
    """Read live per-CPU ``cpufreq`` scaling frequencies and governors from sysfs."""
    cpu_base = Path(sys_root) / "devices" / "system" / "cpu"
    cores: List[Dict[str, Any]] = []
    if cpu_base.is_dir():
        try:
            entries = sorted(cpu_base.iterdir(), key=lambda p: p.name)
        except OSError:
            entries = []
        for entry in entries:
            name = entry.name
            if not (name.startswith("cpu") and name[3:].isdigit()):
                continue
            cf_dir = entry / "cpufreq"
            if not cf_dir.is_dir():
                continue
            cur_khz_s = _read_text_opt(cf_dir / "scaling_cur_freq")
            gov = _read_text_opt(cf_dir / "scaling_governor")
            cur_khz = int(cur_khz_s) if (cur_khz_s and cur_khz_s.isdigit()) else None
            cores.append(
                {
                    "core": int(name[3:]),
                    "cur_freq_khz": cur_khz,
                    "mhz": (cur_khz // 1000) if cur_khz is not None else None,
                    "governor": gov,
                }
            )
    return {"available": bool(cores), "cores": cores}


def collect_devfreq_snapshot(sys_root: Union[str, Path] = "/sys") -> Dict[str, Any]:
    """Read live ``devfreq`` device frequencies and governors from ``/sys/class/devfreq``."""
    df_base = Path(sys_root) / "class" / "devfreq"
    devices: List[Dict[str, Any]] = []
    if df_base.is_dir():
        try:
            entries = sorted(df_base.iterdir(), key=lambda p: p.name)
        except OSError:
            entries = []
        for entry in entries:
            if not entry.is_dir():
                continue
            cur_s = _read_text_opt(entry / "cur_freq")
            min_s = _read_text_opt(entry / "min_freq")
            max_s = _read_text_opt(entry / "max_freq")
            gov = _read_text_opt(entry / "governor")
            devices.append(
                {
                    "device": entry.name,
                    "cur_freq_hz": int(cur_s) if (cur_s and cur_s.isdigit()) else None,
                    "min_freq_hz": int(min_s) if (min_s and min_s.isdigit()) else None,
                    "max_freq_hz": int(max_s) if (max_s and max_s.isdigit()) else None,
                    "governor": gov,
                }
            )
    return {"available": bool(devices), "devices": devices}


def parse_trace_event_counts(
    raw_text: str,
    monitored_events: Sequence[str],
) -> Dict[str, int]:
    """Count occurrences of ``monitored_events`` in an ftrace ``trace`` buffer chunk."""
    allowed = set(monitored_events)
    counts: Dict[str, int] = {ev: 0 for ev in monitored_events}
    for line in raw_text.splitlines():
        if not line or line.startswith("#"):
            continue
        match = _FTRACE_EVENT_RE.search(line)
        if not match:
            continue
        ev_name = match.group(1)
        if ev_name in allowed:
            counts[ev_name] += 1
    return counts


class RollingRateDetector:
    """Bounded sliding-window rate anomaly detector for kernel tracepoint events."""

    def __init__(
        self,
        window_size: int = 30,
        min_warmup: int = 3,
        z_threshold: float = 3.0,
        min_anomaly_rate_hz: float = 5.0,
        rebaseline_after: Optional[int] = 30,
    ) -> None:
        self.window_size = max(3, int(window_size))
        self.min_warmup = max(2, int(min_warmup))
        self.z_threshold = float(z_threshold)
        self.min_anomaly_rate_hz = float(min_anomaly_rate_hz)
        self.rebaseline_after: Optional[int] = (
            None
            if rebaseline_after is None
            else max(self.min_warmup, int(rebaseline_after))
        )
        self._history: Dict[str, Deque[float]] = {}
        self._anomaly_streaks: Dict[str, int] = {}
        self._anomaly_samples: Dict[str, Deque[float]] = {}

    def observe(self, event_name: str, rate_hz: float) -> Optional[Dict[str, Any]]:
        """Record ``rate_hz`` for ``event_name`` and return anomaly info if anomalous."""
        hist = self._history.setdefault(event_name, deque(maxlen=self.window_size))
        anomaly: Optional[Dict[str, Any]] = None
        if len(hist) >= self.min_warmup:
            mean = sum(hist) / len(hist)
            var = sum((x - mean) ** 2 for x in hist) / len(hist)
            std = math.sqrt(var)
            threshold = max(
                self.min_anomaly_rate_hz, mean + self.z_threshold * max(std, 1.0)
            )
            if rate_hz > threshold:
                z_score = (rate_hz - mean) / max(std, 1.0)
                anomaly = {
                    "event": event_name,
                    "rate_hz": round(rate_hz, 3),
                    "baseline_mean_hz": round(mean, 3),
                    "baseline_std_hz": round(std, 3),
                    "threshold_hz": round(threshold, 3),
                    "z_score": round(z_score, 3),
                }

        if anomaly is None:
            hist.append(float(rate_hz))
            self._anomaly_streaks[event_name] = 0
            buf = self._anomaly_samples.get(event_name)
            if buf is not None:
                buf.clear()
        else:
            streak = self._anomaly_streaks.get(event_name, 0) + 1
            self._anomaly_streaks[event_name] = streak
            samples = self._anomaly_samples.setdefault(
                event_name, deque(maxlen=self.window_size)
            )
            samples.append(float(rate_hz))
            if self.rebaseline_after is not None and streak >= self.rebaseline_after:
                self._history[event_name] = deque(samples, maxlen=self.window_size)
                self._anomaly_streaks[event_name] = 0
                samples.clear()

        return anomaly


class TracepointSentinel:
    """Self-healing, bounded kernel tracepoint sentinel."""

    def __init__(
        self,
        out_dir: Union[str, Path] = DEFAULT_OUT_DIR,
        tracing_dir: Optional[Union[str, Path]] = None,
        sys_root: Union[str, Path] = "/sys",
        proc_root: Union[str, Path] = "/proc",
        curated: Mapping[str, Sequence[str]] = CURATED_TRACEPOINTS,
        poll_interval: float = 1.0,
        max_trace_read_bytes: int = DEFAULT_MAX_TRACE_READ_BYTES,
        max_out_bytes: int = DEFAULT_OUT_CAP_BYTES,
        max_file_bytes: int = 1024 * 1024,
        detector: Optional[RollingRateDetector] = None,
        truncate_trace_fallback: bool = False,
        oom_fn: Callable[[], Dict[str, Any]] = _check_dmesg_oom,
    ) -> None:
        self.out_dir = Path(out_dir)
        self.tracing_dir_override = tracing_dir
        self.sys_root = Path(sys_root)
        self.proc_root = Path(proc_root)
        self.curated = curated
        self.poll_interval = max(0.05, float(poll_interval))
        self.max_trace_read_bytes = max(1024, int(max_trace_read_bytes))
        self.max_out_bytes = int(max_out_bytes)
        self.max_file_bytes = int(max_file_bytes)
        self.detector = detector or RollingRateDetector()
        self.truncate_trace_fallback = bool(truncate_trace_fallback)
        self.oom_fn = oom_fn

        self._enabled_paths: List[Path] = []
        self._monitored_events: List[str] = []
        self._stop_requested = False
        self._trace_partial_line: bytes = b""
        self._trace_pipe_fd: Optional[int] = None
        self._keep_trace_pipe_open: bool = False
        self._trace_pipe_errors: int = 0
        self._trace_fallback_offsets: Dict[Path, int] = {}

    def request_stop(self, *_args: Any) -> None:
        self._stop_requested = True

    def _enable_curated(self, resolved_dir: Path) -> List[str]:
        events_dir = resolved_dir / "events"
        enabled_names: List[str] = []
        for subsys, ev_names in self.curated.items():
            for ev in ev_names:
                enable_path = events_dir / subsys / ev / "enable"
                enable_st = _lstat_opt(enable_path)
                if enable_st is None or not stat.S_ISREG(enable_st.st_mode):
                    continue
                cur_val = _read_text_opt(enable_path)
                if cur_val is None:
                    continue
                if cur_val == "0":
                    try:
                        _write_regular_ascii(enable_path, "1\n")
                        self._enabled_paths.append(enable_path)
                        enabled_names.append(ev)
                    except OSError:
                        continue
                elif cur_val == "1":
                    # Already enabled externally; monitor without clobbering on teardown
                    enabled_names.append(ev)
        self._monitored_events = enabled_names
        return enabled_names

    def disable_all_enabled(self) -> Dict[str, Any]:
        """Disable every tracepoint enabled by this sentinel and verify teardown."""
        disabled = 0
        failed: List[str] = []
        for enable_path in list(self._enabled_paths):
            try:
                _write_regular_ascii(enable_path, "0\n")
                disabled += 1
            except OSError:
                failed.append(str(enable_path))

        remaining_enabled: List[str] = []
        for enable_path in list(self._enabled_paths):
            val = _read_text_opt(enable_path)
            if val != "0":
                remaining_enabled.append(str(enable_path))

        self._enabled_paths.clear()
        return {
            "disabled_count": disabled,
            "failed_paths": failed,
            "remaining_enabled": remaining_enabled,
            "enabled_after_teardown": len(remaining_enabled),
        }

    def _close_trace_pipe(self) -> None:
        """Close the persistent non-blocking ``trace_pipe`` fd if open."""
        if self._trace_pipe_fd is not None:
            try:
                os.close(self._trace_pipe_fd)
            except OSError:
                pass
            self._trace_pipe_fd = None

    def _extract_complete_trace_lines(self, raw: bytes) -> str:
        """Prepend carry-over partial line, emit complete lines, and retain bounded tail."""
        if not raw:
            return ""
        buf = self._trace_partial_line + raw
        last_nl = buf.rfind(b"\n")
        if last_nl == -1:
            if len(buf) > MAX_PARTIAL_LINE_BYTES:
                self._trace_partial_line = buf[-MAX_PARTIAL_LINE_BYTES:]
            else:
                self._trace_partial_line = buf
            return ""
        complete = buf[: last_nl + 1]
        remainder = buf[last_nl + 1 :]
        if len(remainder) > MAX_PARTIAL_LINE_BYTES:
            self._trace_partial_line = remainder[-MAX_PARTIAL_LINE_BYTES:]
        else:
            self._trace_partial_line = remainder
        return complete.decode("utf-8", errors="replace")

    def _read_nonblocking_fd(self, fd: int, timeout: float = 0.0) -> bytes:
        """Read up to ``max_trace_read_bytes`` from a non-blocking fd via ``select``."""
        chunks: List[bytes] = []
        remaining = self.max_trace_read_bytes
        while remaining > 0:
            try:
                readable, _, _ = select.select([fd], [], [], timeout)
            except OSError as exc:
                self._trace_pipe_errors += 1
                if exc.errno in _FATAL_TRACE_PIPE_ERRNOS:
                    self._stop_requested = True
                break
            except ValueError:
                self._trace_pipe_errors += 1
                break
            if not readable:
                break
            try:
                chunk = os.read(fd, min(65536, remaining))
            except BlockingIOError:
                break
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    break
                self._trace_pipe_errors += 1
                if exc.errno in _FATAL_TRACE_PIPE_ERRNOS:
                    self._stop_requested = True
                break
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
            timeout = 0.0
        return b"".join(chunks)

    def _read_and_clear_trace(self, trace_path: Path) -> str:
        """Consume up to ``max_trace_read_bytes`` from ``trace_pipe`` (or fixture ``trace``)."""
        trace_path_st = _lstat_opt(trace_path)
        if trace_path.name == "trace_pipe":
            pipe_path = trace_path
            fallback_path = trace_path.parent / "trace"
        elif trace_path_st is not None and stat.S_ISDIR(trace_path_st.st_mode):
            pipe_path = trace_path / "trace_pipe"
            fallback_path = trace_path / "trace"
        else:
            pipe_path = trace_path.parent / "trace_pipe"
            fallback_path = trace_path

        # Prefer non-blocking trace_pipe so the kernel atomically consumes events
        # without a read-then-truncate race window. Never silently fall back to
        # the non-consuming trace buffer when trace_pipe exists (including symlinks)
        # and fails to open.
        pipe_st = _lstat_opt(pipe_path)
        if pipe_st is not None and not stat.S_ISDIR(pipe_st.st_mode):
            if self._trace_pipe_fd is not None:
                raw = self._read_nonblocking_fd(self._trace_pipe_fd)
                return self._extract_complete_trace_lines(raw)

            fd: Optional[int] = None
            try:
                fd = _open_trace_pipe(pipe_path)
            except OSError as exc:
                self._trace_pipe_errors += 1
                if exc.errno in _FATAL_TRACE_PIPE_ERRNOS:
                    self._stop_requested = True
                return ""

            if self._keep_trace_pipe_open:
                self._trace_pipe_fd = fd
                raw = self._read_nonblocking_fd(fd)
                return self._extract_complete_trace_lines(raw)

            try:
                raw = self._read_nonblocking_fd(fd)
                return self._extract_complete_trace_lines(raw)
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass

        # Fallback restricted to synthetic temp-dir fixtures without trace_pipe:
        # track a per-instance byte offset so non-truncated reads do not re-count.
        fallback_str = os.fspath(fallback_path)
        fallback_pre_st = _lstat_opt(fallback_path)
        if fallback_pre_st is None or not stat.S_ISREG(fallback_pre_st.st_mode):
            return ""

        read_flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        try:
            read_fd = os.open(fallback_str, read_flags)
        except OSError:
            return ""

        try:
            fd_st = os.fstat(read_fd)
            if not stat.S_ISREG(fd_st.st_mode):
                return ""
            file_size = fd_st.st_size
            offset = self._trace_fallback_offsets.get(fallback_path, 0)
            if file_size < offset:
                offset = 0
            if offset > 0:
                os.lseek(read_fd, offset, os.SEEK_SET)
            chunks: List[bytes] = []
            remaining = self.max_trace_read_bytes
            while remaining > 0:
                chunk = os.read(read_fd, min(65536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
        except OSError:
            return ""
        finally:
            try:
                os.close(read_fd)
            except OSError:
                pass

        if self.truncate_trace_fallback:
            trunc_flags = (
                os.O_WRONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0)
            )
            trunc_fd: Optional[int] = None
            try:
                trunc_pre_st = os.lstat(fallback_str)
                if stat.S_ISREG(trunc_pre_st.st_mode):
                    trunc_fd = os.open(fallback_str, trunc_flags)
                    trunc_st = os.fstat(trunc_fd)
                    if stat.S_ISREG(trunc_st.st_mode):
                        os.ftruncate(trunc_fd, 0)
            except OSError:
                pass
            finally:
                if trunc_fd is not None:
                    try:
                        os.close(trunc_fd)
                    except OSError:
                        pass
            self._trace_fallback_offsets[fallback_path] = 0
        else:
            self._trace_fallback_offsets[fallback_path] = offset + len(raw)

        return self._extract_complete_trace_lines(raw)

    def run(
        self,
        duration_seconds: Optional[float] = 60.0,
        install_signals: bool = True,
    ) -> Dict[str, Any]:
        """Run the tracepoint sentinel soak and guarantee clean teardown."""
        anomalies_path = self.out_dir / DEFAULT_ANOMALIES_PATH.name
        events_path = self.out_dir / DEFAULT_EVENTS_PATH.name
        soak_path = self.out_dir / DEFAULT_SOAK_REPORT_PATH.name

        resolved = resolve_tracing_dir(self.tracing_dir_override)
        resolved_pipe_st = (
            _lstat_opt(resolved / "trace_pipe") if resolved is not None else None
        )
        resolved_trace_st = (
            _lstat_opt(resolved / "trace") if resolved is not None else None
        )
        has_trace_source = bool(
            resolved is not None
            and (
                (
                    resolved_pipe_st is not None
                    and (
                        stat.S_ISREG(resolved_pipe_st.st_mode)
                        or stat.S_ISFIFO(resolved_pipe_st.st_mode)
                    )
                )
                or (
                    resolved_trace_st is not None
                    and stat.S_ISREG(resolved_trace_st.st_mode)
                )
            )
        )
        if resolved is None or not has_trace_source:
            report = {
                "ts": utc_iso(),
                "state": STATE_STANDBY_NO_DEBUGFS,
                "status": "STANDBY",
                "reason": "debugfs_tracing_unavailable",
                "elapsed_sec": 0.0,
                "lab_cpu_pct": 0.0,
                "peak_total_rss_mb": 0.0,
                "enabled_after_teardown": 0,
                "anomalies_detected": 0,
                "polls": 0,
                "new_oom_events": [],
                "synthetic_records": 0,
            }
            return report

        prev_sigterm = None
        prev_sigint = None
        if install_signals:
            try:
                prev_sigterm = signal.getsignal(signal.SIGTERM)
                prev_sigint = signal.getsignal(signal.SIGINT)
                signal.signal(signal.SIGTERM, self.request_stop)
                signal.signal(signal.SIGINT, self.request_stop)
            except (ValueError, OSError):
                install_signals = False

        self._stop_requested = False
        self._trace_partial_line = b""
        self._trace_fallback_offsets.clear()
        self._trace_pipe_errors = 0
        self._close_trace_pipe()
        self._keep_trace_pipe_open = False

        wall_start = time.monotonic()
        cpu_start = process_cpu_seconds()
        polls = 0
        anomalies_detected = 0
        peak_rss_mb = 0.0
        total_events_observed = 0
        oom_pre: Dict[str, Any] = {"accessible": False, "oom_events": []}
        vmstat_oom_pre: Optional[int] = None
        teardown_info: Dict[str, Any] = {
            "disabled_count": 0,
            "failed_paths": [],
            "remaining_enabled": [],
            "enabled_after_teardown": 0,
        }

        try:
            enabled_names = self._enable_curated(resolved)
            if not enabled_names:
                return {
                    "ts": utc_iso(),
                    "state": STATE_STANDBY_NO_DEBUGFS,
                    "status": "STANDBY",
                    "reason": "no_curated_tracepoints_could_be_enabled",
                    "elapsed_sec": 0.0,
                    "lab_cpu_pct": 0.0,
                    "peak_total_rss_mb": 0.0,
                    "enabled_after_teardown": 0,
                    "anomalies_detected": 0,
                    "polls": 0,
                    "new_oom_events": [],
                    "synthetic_records": 0,
                }

            oom_pre = self.oom_fn()
            vmstat_oom_pre = _read_vmstat_oom_kill(self.proc_root)

            append_bounded_jsonl(
                events_path,
                {
                    "ts": utc_iso(),
                    "event": "sentinel_started",
                    "tracing_dir": str(resolved),
                    "monitored_events": enabled_names,
                    "enabled_by_lab": len(self._enabled_paths),
                },
                max_file_bytes=self.max_file_bytes,
                max_dir_bytes=self.max_out_bytes,
            )

            trace_path = resolved / "trace"
            pipe_path = resolved / "trace_pipe"
            self._keep_trace_pipe_open = True
            startup_pipe_st = _lstat_opt(pipe_path)
            if startup_pipe_st is not None and not stat.S_ISDIR(startup_pipe_st.st_mode):
                try:
                    self._trace_pipe_fd = _open_trace_pipe(pipe_path)
                except OSError:
                    self._trace_pipe_errors += 1
                    self._trace_pipe_fd = None
                    self._stop_requested = True

            last_poll_t = time.monotonic()
            deadline = (
                None
                if duration_seconds is None
                else (wall_start + max(0.0, float(duration_seconds)))
            )
            min_score_dt = self.poll_interval * MIN_SCORE_WINDOW_RATIO

            while not self._stop_requested:
                now_t = time.monotonic()
                if deadline is not None and now_t >= deadline:
                    break

                sleep_for = self.poll_interval
                if deadline is not None:
                    sleep_for = min(sleep_for, max(0.0, deadline - now_t))
                if sleep_for > 0:
                    time.sleep(sleep_for)
                if self._stop_requested:
                    break

                poll_t = time.monotonic()
                dt = max(1e-3, poll_t - last_poll_t)
                last_poll_t = poll_t

                raw_trace = self._read_and_clear_trace(trace_path)
                counts = parse_trace_event_counts(raw_trace, enabled_names)
                polls += 1
                total_events_observed += sum(counts.values())

                rss_mb, _ = measure_pipeline_rss_mb(proc_root=str(self.proc_root))
                if rss_mb > peak_rss_mb:
                    peak_rss_mb = rss_mb

                poll_anomalies: List[Dict[str, Any]] = []
                if dt >= min_score_dt:
                    for ev_name, cnt in counts.items():
                        rate_hz = cnt / dt
                        hit = self.detector.observe(ev_name, rate_hz)
                        if hit is not None:
                            hit["count"] = cnt
                            hit["window_sec"] = round(dt, 3)
                            poll_anomalies.append(hit)

                if poll_anomalies:
                    cpufreq_snap = collect_cpufreq_snapshot(self.sys_root)
                    devfreq_snap = collect_devfreq_snapshot(self.sys_root)
                    for hit in poll_anomalies:
                        anomalies_detected += 1
                        record = {
                            "ts": utc_iso(),
                            "state": STATE_LIVE_SENTINEL,
                            "anomaly": hit,
                            "cpufreq": cpufreq_snap,
                            "devfreq": devfreq_snap,
                            "rss_mb": rss_mb,
                        }
                        append_bounded_jsonl(
                            anomalies_path,
                            record,
                            max_file_bytes=self.max_file_bytes,
                            max_dir_bytes=self.max_out_bytes,
                        )
        finally:
            self._close_trace_pipe()
            self._keep_trace_pipe_open = False
            self._trace_partial_line = b""
            self._trace_fallback_offsets.clear()
            teardown_info = self.disable_all_enabled()
            if install_signals:
                try:
                    if prev_sigterm is not None:
                        signal.signal(signal.SIGTERM, prev_sigterm)
                    if prev_sigint is not None:
                        signal.signal(signal.SIGINT, prev_sigint)
                except (ValueError, OSError):
                    pass

            append_bounded_jsonl(
                events_path,
                {
                    "ts": utc_iso(),
                    "event": "sentinel_teardown",
                    "teardown": teardown_info,
                },
                max_file_bytes=self.max_file_bytes,
                max_dir_bytes=self.max_out_bytes,
            )

        elapsed_sec = round(max(0.0, time.monotonic() - wall_start), 3)
        cpu_delta = max(0.0, process_cpu_seconds() - cpu_start)
        lab_cpu_pct = compute_cpu_overhead_pct(cpu_delta, elapsed_sec)
        if peak_rss_mb == 0.0:
            peak_rss_mb, _ = measure_pipeline_rss_mb(proc_root=str(self.proc_root))

        oom_post = self.oom_fn()
        vmstat_oom_post = _read_vmstat_oom_kill(self.proc_root)
        dmesg_accessible = bool(oom_pre.get("accessible", False)) and bool(
            oom_post.get("accessible", False)
        )
        vmstat_oom_accessible = (
            vmstat_oom_pre is not None and vmstat_oom_post is not None
        )
        oom_observable = dmesg_accessible or vmstat_oom_accessible

        new_oom_events: List[str] = []
        if bool(oom_post.get("accessible", False)):
            pre_events = list(oom_pre.get("oom_events") or [])
            post_events = list(oom_post.get("oom_events") or [])
            new_oom_events.extend(e for e in post_events if e not in pre_events)
        if vmstat_oom_accessible and vmstat_oom_post > vmstat_oom_pre:
            delta = vmstat_oom_post - vmstat_oom_pre
            new_oom_events.append(
                f"vmstat oom_kill increased by {delta} "
                f"({vmstat_oom_pre} -> {vmstat_oom_post})"
            )

        passed = (
            teardown_info["enabled_after_teardown"] == 0
            and len(teardown_info["failed_paths"]) == 0
            and self._trace_pipe_errors == 0
            and polls > 0
            and oom_observable is True
            and lab_cpu_pct < CPU_OVERHEAD_BUDGET_PCT
            and peak_rss_mb < RSS_BUDGET_MB
            and len(new_oom_events) == 0
        )
        if passed:
            reason = "sentinel_soak_complete"
        elif new_oom_events:
            reason = "sentinel_oom_detected"
        elif not oom_observable:
            reason = "sentinel_oom_observability_unavailable"
        elif self._trace_pipe_errors > 0:
            reason = "sentinel_trace_pipe_errors"
        elif polls <= 0:
            reason = "sentinel_zero_polls"
        else:
            reason = "sentinel_budget_or_teardown_failed"

        soak_state = (
            STATE_STANDBY_NO_DEBUGFS
            if self._trace_pipe_errors > 0
            else STATE_LIVE_SENTINEL
        )

        soak_report = {
            "ts": utc_iso(),
            "state": soak_state,
            "status": "PASS" if passed else "FAIL",
            "reason": reason,
            "elapsed_sec": elapsed_sec,
            "duration_nominal_sec": duration_seconds,
            "lab_cpu_sec": round(cpu_delta, 4),
            "lab_cpu_pct": lab_cpu_pct,
            "cpu_budget_pct": CPU_OVERHEAD_BUDGET_PCT,
            "peak_total_rss_mb": peak_rss_mb,
            "rss_budget_mb": RSS_BUDGET_MB,
            "polls": polls,
            "total_events_observed": total_events_observed,
            "anomalies_detected": anomalies_detected,
            "trace_pipe_errors": self._trace_pipe_errors,
            "monitored_events": list(self._monitored_events),
            "teardown": teardown_info,
            "enabled_after_teardown": teardown_info["enabled_after_teardown"],
            "dmesg_accessible": dmesg_accessible,
            "vmstat_oom_accessible": vmstat_oom_accessible,
            "oom_observable": oom_observable,
            "new_oom_events": new_oom_events,
            "synthetic_records": 0,
        }
        write_json_atomic(soak_path, soak_report)
        return soak_report
