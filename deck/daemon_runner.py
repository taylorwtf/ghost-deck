#!/usr/bin/env python3
"""Shared standard-library daemon loop runner and safe I/O helpers for Ghost Deck.

Provides:
- DaemonRunner: bounded exponential backoff with jitter, graceful SIGINT/SIGTERM
  shutdown, rate-limited structured fault logging to stderr, and diagnostic status.
- RateLimitedFaultLogger: rate-limited structured JSON fault logging for non-fatal
  in-cycle errors.
- safe_stat / safe_listdir_stats: TOCTOU-safe directory entry statting.
- atomic_write_json: context-managed atomic JSON file writes.
"""

import json
import os
import random
import signal
import sys
import threading
import time
from typing import Any, Callable, Dict, List, NamedTuple, Optional


class FileStat(NamedTuple):
    """Snapshot of a directory entry's path, mtime, and size."""
    path: str
    mtime: float
    size: int


def safe_stat(path: str) -> Optional[os.stat_result]:
    """Stat a path, returning None if the entry vanished (FileNotFoundError)."""
    try:
        return os.stat(path)
    except FileNotFoundError:
        return None


def safe_listdir_stats(directory: str) -> List[FileStat]:
    """List directory entries and stat each one, skipping entries that vanish mid-scan."""
    entries: List[FileStat] = []
    for name in os.listdir(directory):
        path = os.path.join(directory, name)
        st = safe_stat(path)
        if st is None:
            continue
        entries.append(FileStat(path=path, mtime=st.st_mtime, size=st.st_size))
    return entries


def atomic_write_json(path: str, data: Any, **json_kwargs: Any) -> None:
    """Write JSON atomically via a per-PID temporary file and os.replace."""
    tmp = "%s.%d.tmp" % (path, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, **json_kwargs)
            fh.flush()
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class RateLimitedFaultLogger:
    """Emits rate-limited structured JSON fault records to stderr."""

    def __init__(
        self,
        daemon: str,
        log_interval_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        stderr: Any = None,
    ) -> None:
        self.daemon = daemon
        self.log_interval_s = max(0.0, float(log_interval_s))
        self._clock = clock
        self._stderr = stderr
        self._last_key: Optional[tuple] = None
        self._last_emit_ts: Optional[float] = None
        self._suppressed: int = 0
        self.last_fault: Optional[Dict[str, Any]] = None

    def _stream(self) -> Any:
        return self._stderr if self._stderr is not None else sys.stderr

    def _write(self, record: Dict[str, Any]) -> None:
        stream = self._stream()
        try:
            stream.write(json.dumps(record, sort_keys=True) + "\n")
            stream.flush()
        except Exception:
            pass

    def log(
        self,
        context: str,
        exc: BaseException,
        *,
        consecutive_errors: Optional[int] = None,
        backoff_s: Optional[float] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Record a fault and emit a structured log line if not rate-limited.

        Returns True if a log line was emitted, False if rate-limited/suppressed.
        """
        now = self._clock()
        err_type = type(exc).__name__
        err_msg = str(exc)
        key = (context, err_type, err_msg)

        record: Dict[str, Any] = {
            "ts": time.strftime("%FT%T%z"),
            "daemon": self.daemon,
            "event": "fault",
            "context": context,
            "error_type": err_type,
            "error": err_msg,
        }
        if consecutive_errors is not None:
            record["consecutive_errors"] = consecutive_errors
        if backoff_s is not None:
            record["backoff_s"] = round(backoff_s, 3)
        if extra:
            record.update(extra)

        self.last_fault = dict(record)

        should_emit = (
            self._last_emit_ts is None
            or key != self._last_key
            or (now - self._last_emit_ts) >= self.log_interval_s
        )
        if not should_emit:
            self._suppressed += 1
            return False

        if self._suppressed > 0:
            record["suppressed"] = self._suppressed
            self._suppressed = 0

        self._last_key = key
        self._last_emit_ts = now
        self._write(record)
        return True

    def log_recovery(self, prior_errors: int) -> None:
        """Emit a structured recovery event after a clean cycle follows faults."""
        record: Dict[str, Any] = {
            "ts": time.strftime("%FT%T%z"),
            "daemon": self.daemon,
            "event": "recovered",
            "prior_errors": prior_errors,
        }
        if self._suppressed > 0:
            record["suppressed"] = self._suppressed
            self._suppressed = 0
        self._last_key = None
        self._last_emit_ts = None
        self._write(record)

    def log_shutdown(self, reason: str) -> None:
        """Emit a structured shutdown event."""
        self._write({
            "ts": time.strftime("%FT%T%z"),
            "daemon": self.daemon,
            "event": "shutdown",
            "reason": reason,
        })


class DaemonRunner:
    """Reusable daemon loop runner with bounded exponential backoff and signal handling."""

    def __init__(
        self,
        name: str,
        cycle_fn: Callable[[], Any],
        interval_s: float,
        *,
        min_interval_s: float = 0.0,
        fixed_rate: bool = False,
        backoff_base_s: float = 1.0,
        backoff_max_s: float = 60.0,
        backoff_factor: float = 2.0,
        jitter_ratio: float = 0.2,
        log_interval_s: float = 30.0,
        on_error: Optional[Callable[[Exception, Dict[str, Any]], None]] = None,
        install_signals: bool = True,
        stop_event: Optional[threading.Event] = None,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Optional[Callable[[float], Any]] = None,
        rand_fn: Callable[[], float] = random.random,
        stderr: Any = None,
    ) -> None:
        self.name = name
        self.cycle_fn = cycle_fn
        self.interval_s = max(0.0, float(interval_s))
        self.min_interval_s = max(0.0, float(min_interval_s))
        self.fixed_rate = bool(fixed_rate)
        self.backoff_base_s = max(0.0, float(backoff_base_s))
        self.backoff_max_s = max(self.backoff_base_s, float(backoff_max_s))
        self.backoff_factor = max(1.0, float(backoff_factor))
        self.jitter_ratio = max(0.0, min(1.0, float(jitter_ratio)))
        self.on_error = on_error
        self.install_signals = install_signals
        self.stop_event = stop_event if stop_event is not None else threading.Event()
        self._clock = clock
        self._sleep_fn = sleep_fn
        self._rand_fn = rand_fn
        self._fault_logger = RateLimitedFaultLogger(
            daemon=name,
            log_interval_s=log_interval_s,
            clock=clock,
            stderr=stderr,
        )

        self.cycles: int = 0
        self.total_errors: int = 0
        self.consecutive_errors: int = 0
        self.current_backoff_s: float = 0.0
        self.stop_reason: Optional[str] = None

    @property
    def last_fault(self) -> Optional[Dict[str, Any]]:
        return self._fault_logger.last_fault

    def status(self) -> Dict[str, Any]:
        """Return current diagnostic state for logging or inspection."""
        return {
            "daemon": self.name,
            "cycles": self.cycles,
            "total_errors": self.total_errors,
            "consecutive_errors": self.consecutive_errors,
            "current_backoff_s": round(self.current_backoff_s, 3),
            "last_fault": self.last_fault,
        }

    def stop(self, reason: str = "stop_requested") -> None:
        """Signal the runner to exit cleanly."""
        if self.stop_reason is None:
            self.stop_reason = reason
        self.stop_event.set()

    def compute_backoff(self, consecutive_errors: int) -> float:
        """Compute bounded exponential backoff with symmetric jitter, capped at backoff_max_s."""
        if consecutive_errors <= 0 or self.backoff_base_s <= 0:
            return 0.0
        raw = self.backoff_base_s * (self.backoff_factor ** (consecutive_errors - 1))
        capped = min(self.backoff_max_s, raw)
        if self.jitter_ratio > 0:
            # Uniform jitter in [capped * (1 - jitter_ratio), min(backoff_max_s, capped * (1 + jitter_ratio))]
            delta = (2.0 * self._rand_fn() - 1.0) * self.jitter_ratio * capped
            delay = max(0.0, min(self.backoff_max_s, capped + delta))
        else:
            delay = capped
        return delay

    def _wait(self, delay: float) -> None:
        if delay <= 0 or self.stop_event.is_set():
            return
        if self._sleep_fn is not None:
            self._sleep_fn(delay)
        else:
            self.stop_event.wait(delay)

    def run_once(self) -> float:
        """Execute a single cycle and return the delay before the next cycle."""
        t0 = self._clock()
        self.cycles += 1
        try:
            self.cycle_fn()
        except Exception as exc:
            self.total_errors += 1
            self.consecutive_errors += 1
            delay = self.compute_backoff(self.consecutive_errors)
            self.current_backoff_s = delay
            self._fault_logger.log(
                "cycle",
                exc,
                consecutive_errors=self.consecutive_errors,
                backoff_s=delay,
            )
            if self.on_error is not None:
                try:
                    self.on_error(exc, self.status())
                except Exception:
                    pass
            return delay

        if self.consecutive_errors > 0:
            prior = self.consecutive_errors
            self.consecutive_errors = 0
            self.current_backoff_s = 0.0
            self._fault_logger.log_recovery(prior)

        if self.fixed_rate:
            elapsed = max(0.0, self._clock() - t0)
            return max(self.min_interval_s, self.interval_s - elapsed)
        return max(self.min_interval_s, self.interval_s)

    def run(self, max_cycles: Optional[int] = None) -> Dict[str, Any]:
        """Run the daemon loop until stopped by signal, stop(), or max_cycles."""
        prev_handlers: Dict[int, Any] = {}
        installed = False

        if self.install_signals and threading.current_thread() is threading.main_thread():
            def _handle_signal(signum: int, _frame: Any) -> None:
                try:
                    sig_name = signal.Signals(signum).name
                except Exception:
                    sig_name = str(signum)
                self.stop(reason=sig_name)

            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    prev_handlers[sig] = signal.getsignal(sig)
                    signal.signal(sig, _handle_signal)
                    installed = True
                except (ValueError, OSError):
                    pass

        ran = 0
        try:
            while not self.stop_event.is_set():
                if max_cycles is not None and ran >= max_cycles:
                    break
                delay = self.run_once()
                ran += 1
                if max_cycles is not None and ran >= max_cycles:
                    break
                if not self.stop_event.is_set():
                    self._wait(delay)
        except KeyboardInterrupt:
            self.stop(reason="SIGINT")
        finally:
            if installed:
                for sig, handler in prev_handlers.items():
                    try:
                        signal.signal(sig, handler)
                    except (ValueError, OSError):
                        pass
            if self.stop_reason is not None:
                self._fault_logger.log_shutdown(self.stop_reason)

        return self.status()
