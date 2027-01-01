#!/usr/bin/env python3
# deck_cycle.py <daemon_abs_path> — stop exactly the python proc for one daemon;
# supervisor relaunches within 20s. Never touches boot wrappers or itself.
import os
import signal
import sys
import time

PYTHON_BIN = "/usr/bin/python3"
GRACE_TIMEOUT = 6.0
PGROUP_TERM_TIMEOUT = 2.0
KILL_WAIT_TIMEOUT = 1.0
POLL_INTERVAL = 0.05


def _read_proc_argv(cmdline_path):
    """Read and parse a /proc/<pid>/cmdline file into decoded argv tokens."""
    with open(cmdline_path, "rb") as fh:
        raw = fh.read()
    stripped = raw.rstrip(b"\0")
    if not stripped:
        return []
    return [part.decode("utf-8", "replace") for part in stripped.split(b"\0")]


def _read_proc_stat(proc_root, pid):
    """Return (state, pgrp) from <proc_root>/<pid>/stat, or None if unavailable."""
    stat_path = os.path.join(proc_root, str(pid), "stat")
    with open(stat_path, "r", encoding="utf-8", errors="replace") as fh:
        txt = fh.read()
    rparen = txt.rfind(")")
    if rparen == -1:
        return None
    fields = txt[rparen + 1 :].split()
    if len(fields) < 3:
        return None
    try:
        return fields[0], int(fields[2])
    except ValueError:
        return None


def _is_pid_alive(pid, proc_root="/proc"):
    """Return True if pid is live and non-zombie."""
    try:
        info = _read_proc_stat(proc_root, pid)
    except FileNotFoundError:
        return False
    except OSError:
        if proc_root != "/proc":
            return False
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
    if info is None:
        return False
    state, _pgrp = info
    return state not in ("Z", "X")


def _is_pgroup_alive(pgid, proc_root="/proc"):
    """Return True if any live non-zombie process belongs to process group pgid."""
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return False
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            info = _read_proc_stat(proc_root, int(entry))
        except OSError:
            continue
        if info is None:
            continue
        state, pgrp = info
        if state not in ("Z", "X") and pgrp == pgid:
            return True
    return False


def _wait_for_exit(check_alive_fn, timeout, poll_interval=POLL_INTERVAL):
    """Poll check_alive_fn until False or timeout expires. Returns True if exited."""
    if not check_alive_fn():
        return True
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return not check_alive_fn()
        time.sleep(min(poll_interval, remaining))
        if not check_alive_fn():
            return True


def cycle_daemon(
    path,
    proc_root="/proc",
    self_pid=None,
    kill_fn=None,
    stdout=None,
    stderr=None,
    killpg_fn=None,
    getpgid_fn=None,
    is_alive_fn=None,
    grace_timeout=GRACE_TIMEOUT,
    pgroup_term_timeout=PGROUP_TERM_TIMEOUT,
    poll_interval=POLL_INTERVAL,
):
    """Send SIGTERM to matching /usr/bin/python3 -u <path> processes, wait for
    graceful exit, and escalate to process-group SIGTERM/SIGKILL if still alive.

    Process-group signaling is strictly guarded by ``getpgid(pid) == pid`` and
    never targets this script's own process group.

    Returns the list of PIDs (as ints) that were successfully signaled.
    """
    if self_pid is None:
        self_pid = os.getpid()
    if kill_fn is None:
        kill_fn = os.kill
    if killpg_fn is None:
        killpg_fn = os.killpg
    if getpgid_fn is None:
        getpgid_fn = os.getpgid
    if stdout is None:
        stdout = sys.stdout
    if stderr is None:
        stderr = sys.stderr

    try:
        self_pgid = getpgid_fn(self_pid)
    except OSError:
        self_pgid = None

    stopped = []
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
            try:
                pgid = getpgid_fn(pid)
            except OSError:
                pgid = None
            has_own_pgroup = pgid == pid and pgid != self_pgid

            try:
                kill_fn(pid, signal.SIGTERM)
            except ProcessLookupError:
                continue
            except OSError as exc:
                stderr.write("FAILED to stop %s pid=%d: %s\n" % (path, pid, exc))
                continue

            def _target_alive(_pid=pid, _own_pg=has_own_pgroup):
                if is_alive_fn is not None:
                    return bool(is_alive_fn(_pid, _own_pg))
                if _own_pg:
                    return _is_pgroup_alive(_pid, proc_root=proc_root)
                return _is_pid_alive(_pid, proc_root=proc_root)

            if not _wait_for_exit(_target_alive, grace_timeout, poll_interval=poll_interval):
                if has_own_pgroup:
                    try:
                        killpg_fn(pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    except OSError as exc:
                        stderr.write(
                            "FAILED to signal pgroup %s pgid=%d: %s\n"
                            % (path, pid, exc)
                        )
                    if not _wait_for_exit(
                        _target_alive, pgroup_term_timeout, poll_interval=poll_interval
                    ):
                        try:
                            killpg_fn(pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        except OSError as exc:
                            stderr.write(
                                "FAILED to kill pgroup %s pgid=%d: %s\n"
                                % (path, pid, exc)
                            )
                        _wait_for_exit(
                            _target_alive, KILL_WAIT_TIMEOUT, poll_interval=poll_interval
                        )
                else:
                    try:
                        kill_fn(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    except OSError as exc:
                        stderr.write(
                            "FAILED to kill %s pid=%d: %s\n" % (path, pid, exc)
                        )
                    _wait_for_exit(
                        _target_alive, KILL_WAIT_TIMEOUT, poll_interval=poll_interval
                    )

            stdout.write("STOPPED %s pid=%d\n" % (path, pid))
            stopped.append(pid)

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
