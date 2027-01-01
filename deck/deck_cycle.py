#!/usr/bin/env python3
# deck_cycle.py <daemon_abs_path> — stop exactly the python proc for one daemon;
# supervisor relaunches within 20s. Never touches boot wrappers or itself.
import os
import signal
import sys
import time

PYTHON_BIN = "/usr/bin/python3"
DEFAULT_GRACE_TIMEOUT = 5.0
DEFAULT_POLL_INTERVAL = 0.05


def _read_proc_argv(cmdline_path):
    """Read and parse a /proc/<pid>/cmdline file into decoded argv tokens."""
    with open(cmdline_path, "rb") as fh:
        raw = fh.read()
    stripped = raw.rstrip(b"\0")
    if not stripped:
        return []
    return [part.decode("utf-8", "replace") for part in stripped.split(b"\0")]


def _read_proc_stat_state_pgrp(stat_path):
    """Read (state, pgrp) from a /proc/<pid>/stat file, or return None."""
    try:
        with open(stat_path, "r", encoding="utf-8", errors="replace") as fh:
            raw = fh.read()
    except OSError:
        return None
    rparen = raw.rfind(")")
    if rparen == -1:
        return None
    fields = raw[rparen + 1 :].split()
    if len(fields) < 3:
        return None
    try:
        return fields[0], int(fields[2])
    except ValueError:
        return None


def _pgid_has_live_processes(pgid, proc_root="/proc", killpg_fn=None):
    """Return True if any non-zombie process remains in process group pgid."""
    saw_stat = False
    try:
        entries = os.listdir(proc_root)
    except OSError:
        entries = []

    for entry in entries:
        if not entry.isdigit():
            continue
        parsed = _read_proc_stat_state_pgrp(os.path.join(proc_root, entry, "stat"))
        if parsed is None:
            continue
        saw_stat = True
        state, pgrp = parsed
        if pgrp == pgid and state not in ("Z", "X"):
            return True

    if saw_stat:
        return False

    if killpg_fn is not None:
        try:
            killpg_fn(pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
    return False


def cycle_daemon(
    path,
    proc_root="/proc",
    self_pid=None,
    kill_fn=None,
    killpg_fn=None,
    getpgid_fn=None,
    grace_timeout=DEFAULT_GRACE_TIMEOUT,
    poll_interval=DEFAULT_POLL_INTERVAL,
    sleep_fn=None,
    monotonic_fn=None,
    pgid_alive_fn=None,
    stdout=None,
    stderr=None,
):
    """Stop matching /usr/bin/python3 -u <path> daemon processes.

    When a matched PID leads its own process group (os.getpgid(pid) == pid),
    sends SIGTERM to the entire process group via os.killpg, waits up to
    grace_timeout for live processes in the group to exit, and escalates to
    os.killpg(pid, SIGKILL) if any linger. Non-leader PIDs fall back to
    single-PID SIGTERM so caller shell sessions are never signaled.

    Returns the list of PIDs (as ints) that were successfully signaled.
    """
    if self_pid is None:
        self_pid = os.getpid()
    using_default_kill = kill_fn is None
    if kill_fn is None:
        kill_fn = os.kill
    if killpg_fn is None and using_default_kill:
        killpg_fn = os.killpg
    if getpgid_fn is None and killpg_fn is not None:
        if proc_root == "/proc" or not using_default_kill:
            getpgid_fn = os.getpgid
    if sleep_fn is None:
        sleep_fn = time.sleep
    if monotonic_fn is None:
        monotonic_fn = time.monotonic
    if stdout is None:
        stdout = sys.stdout
    if stderr is None:
        stderr = sys.stderr

    self_pgid = None
    if getpgid_fn is not None:
        try:
            self_pgid = getpgid_fn(self_pid)
        except OSError:
            self_pgid = None

    stopped = []
    pgid_targets = []
    try:
        entries = os.listdir(proc_root)
    except OSError as exc:
        stderr.write("FAILED to list %s: %s\n" % (proc_root, exc))
        return stopped

    pid_entries = []
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            pid = int(entry)
        except ValueError:
            continue
        pid_entries.append((pid, entry))
    pid_entries.sort()

    for pid, pid_str in pid_entries:
        if pid == self_pid:
            continue
        cmdline_path = os.path.join(proc_root, pid_str, "cmdline")
        try:
            argv = _read_proc_argv(cmdline_path)
        except OSError:
            continue
        if (
            len(argv) >= 3
            and argv[0] == PYTHON_BIN
            and argv[1] == "-u"
            and argv[2] == path
        ):
            use_pgid = False
            if killpg_fn is not None and getpgid_fn is not None:
                try:
                    pgid = getpgid_fn(pid)
                except ProcessLookupError:
                    continue
                except OSError:
                    pgid = None
                if pgid == pid and (self_pgid is None or pgid != self_pgid):
                    use_pgid = True

            try:
                if use_pgid:
                    killpg_fn(pid, signal.SIGTERM)
                else:
                    kill_fn(pid, signal.SIGTERM)
            except ProcessLookupError:
                continue
            except OSError as exc:
                stderr.write("FAILED to stop %s pid=%d: %s\n" % (path, pid, exc))
                continue
            stdout.write("STOPPED %s pid=%d\n" % (path, pid))
            stopped.append(pid)
            if use_pgid:
                pgid_targets.append(pid)

    if pgid_targets and killpg_fn is not None:
        check_alive = (
            pgid_alive_fn
            if pgid_alive_fn is not None
            else (lambda pgid: _pgid_has_live_processes(pgid, proc_root=proc_root, killpg_fn=killpg_fn))
        )
        remaining = list(pgid_targets)
        deadline = monotonic_fn() + max(0.0, float(grace_timeout))
        poll_step = max(0.001, float(poll_interval))
        while remaining:
            remaining = [pgid for pgid in remaining if check_alive(pgid)]
            if not remaining:
                break
            now = monotonic_fn()
            if now >= deadline:
                break
            sleep_fn(min(poll_step, max(0.0, deadline - now)))

        for pgid in remaining:
            try:
                killpg_fn(pgid, signal.SIGKILL)
            except ProcessLookupError:
                continue
            except OSError as exc:
                stderr.write("FAILED to SIGKILL %s pgid=%d: %s\n" % (path, pgid, exc))
                continue
            stdout.write("KILLED %s pgid=%d\n" % (path, pgid))

    return stopped


def main(argv=None, proc_root="/proc"):
    if argv is None:
        argv = sys.argv[1:]
    if len(argv) != 1 or not argv[0]:
        sys.stderr.write("usage: deck_cycle.py <daemon_abs_path>\n")
        return 2
    cycle_daemon(argv[0], proc_root=proc_root)
    return 0


if __name__ == "__main__":
    sys.exit(main())
