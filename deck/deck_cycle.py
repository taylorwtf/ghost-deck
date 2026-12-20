#!/usr/bin/env python3
# deck_cycle.py <daemon_abs_path> — stop exactly the python proc for one daemon;
# supervisor relaunches within 20s. Never touches boot wrappers or itself.
import os
import signal
import sys
import time

GRACE_TIMEOUT_S = 8.0
PG_TERM_TIMEOUT_S = 3.0
KILL_TIMEOUT_S = 2.0
POLL_INTERVAL_S = 0.1


def _read_proc_stat(pid, proc_root="/proc"):
    """Return (state, pgrp) from /proc/<pid>/stat, or None if unavailable."""
    try:
        with open(os.path.join(proc_root, str(pid), "stat"), "r", encoding="utf8", errors="ignore") as fh:
            data = fh.read()
    except OSError:
        return None
    rparen = data.rfind(")")
    if rparen == -1:
        return None
    fields = data[rparen + 2:].split()
    if len(fields) < 3:
        return None
    try:
        return fields[0], int(fields[2])
    except ValueError:
        return None


def _pid_alive(pid, proc_root="/proc"):
    """Return True if pid exists and is not a zombie/dead process."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    info = _read_proc_stat(pid, proc_root=proc_root)
    if info is not None and info[0] in ("Z", "X"):
        return False
    return True


def _pgid_alive(pgid, proc_root="/proc"):
    """Return True if any non-zombie process remains in process group pgid."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return True
    for entry in entries:
        if not entry.isdigit():
            continue
        info = _read_proc_stat(int(entry), proc_root=proc_root)
        if info is not None and info[1] == pgid and info[0] not in ("Z", "X"):
            return True
    return False


def _wait_until_gone(pid, pgid, timeout_s, poll_interval=POLL_INTERVAL_S, proc_root="/proc"):
    """Poll until pid (and pgid if set) has no live non-zombie processes."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    while True:
        alive = _pid_alive(pid, proc_root=proc_root)
        if not alive and pgid is not None:
            alive = _pgid_alive(pgid, proc_root=proc_root)
        if not alive:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(poll_interval, remaining))


def find_daemon_pids(path, proc_root="/proc", python_bin="/usr/bin/python3"):
    """Find PIDs whose cmdline matches '<python_bin> -u <path> ' (excluding self)."""
    needle = "%s -u %s " % (python_bin, path)
    my_pid = os.getpid()
    matched = []
    for entry in os.listdir(proc_root):
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == my_pid:
            continue
        try:
            with open(os.path.join(proc_root, entry, "cmdline"), "rb") as fh:
                c = fh.read().replace(b"\0", b" ").decode("utf8", "ignore")
        except Exception:
            continue
        if c == needle:
            matched.append(pid)
    return matched


def stop_daemon(
    pid,
    grace_timeout=GRACE_TIMEOUT_S,
    pg_term_timeout=PG_TERM_TIMEOUT_S,
    kill_timeout=KILL_TIMEOUT_S,
    poll_interval=POLL_INTERVAL_S,
    proc_root="/proc",
):
    """Stop a daemon PID gracefully, escalating to its dedicated process group if needed.

    Only signals process group ``pid`` when ``os.getpgid(pid) == pid`` and it is
    not our own process group (matching ``start_new_session=True`` in deck_supervisor.py).
    Returns one of: ``"already_gone"``, ``"sigterm"``, ``"pg_sigterm"``,
    ``"pg_sigkill"``, ``"sigkill"``.
    """
    own_pgid = os.getpgrp()
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        return "already_gone"
    except PermissionError:
        pgid = None

    target_pgid = pid if (pgid == pid and pgid != own_pgid) else None

    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        if target_pgid is None or not _pgid_alive(target_pgid, proc_root=proc_root):
            return "already_gone"

    if _wait_until_gone(pid, target_pgid, grace_timeout, poll_interval=poll_interval, proc_root=proc_root):
        return "sigterm"

    if target_pgid is not None:
        try:
            os.killpg(target_pgid, signal.SIGTERM)
        except ProcessLookupError:
            return "pg_sigterm"
        if _wait_until_gone(pid, target_pgid, pg_term_timeout, poll_interval=poll_interval, proc_root=proc_root):
            return "pg_sigterm"
        try:
            os.killpg(target_pgid, signal.SIGKILL)
        except ProcessLookupError:
            return "pg_sigkill"
        _wait_until_gone(pid, target_pgid, kill_timeout, poll_interval=poll_interval, proc_root=proc_root)
        return "pg_sigkill"

    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return "sigkill"
    _wait_until_gone(pid, None, kill_timeout, poll_interval=poll_interval, proc_root=proc_root)
    return "sigkill"


def cycle_daemon(
    path,
    grace_timeout=GRACE_TIMEOUT_S,
    pg_term_timeout=PG_TERM_TIMEOUT_S,
    kill_timeout=KILL_TIMEOUT_S,
    poll_interval=POLL_INTERVAL_S,
    proc_root="/proc",
    python_bin="/usr/bin/python3",
):
    results = []
    for pid in find_daemon_pids(path, proc_root=proc_root, python_bin=python_bin):
        outcome = stop_daemon(
            pid,
            grace_timeout=grace_timeout,
            pg_term_timeout=pg_term_timeout,
            kill_timeout=kill_timeout,
            poll_interval=poll_interval,
            proc_root=proc_root,
        )
        print("STOPPED %s pid=%s (%s)" % (path, pid, outcome))
        results.append((pid, outcome))
    return results


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if not args:
        sys.stderr.write("usage: deck_cycle.py <daemon_abs_path>\n")
        sys.exit(2)
    cycle_daemon(args[0])


if __name__ == "__main__":
    main()
