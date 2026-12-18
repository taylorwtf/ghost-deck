#!/usr/bin/env python3
# deck_cycle.py <daemon_abs_path> — stop exactly the python proc for one daemon;
# supervisor relaunches within 20s. Never touches boot wrappers or itself.
import os
import signal
import sys
import time

DEFAULT_TERM_TIMEOUT = float(os.environ.get("DECK_CYCLE_TERM_TIMEOUT", "5.0"))
DEFAULT_KILL_TIMEOUT = float(os.environ.get("DECK_CYCLE_KILL_TIMEOUT", "2.0"))
POLL_INTERVAL = 0.05

_PY_ARG_OPTIONS = {"-W", "-X", "--check-hash-based-pycs"}


def matches_target(tokens, target_path):
    """Return True if argv tokens represent a Python process running target_path."""
    if len(tokens) < 2:
        return False
    exe_base = os.path.basename(tokens[0])
    if not exe_base.startswith("python"):
        return False

    norm_target = os.path.normpath(target_path)
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("-c", "-m", "-") or tok.startswith("-c") or tok.startswith("-m"):
            return False
        if tok in _PY_ARG_OPTIONS:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return os.path.normpath(tok) == norm_target
    return False


def read_cmdline_tokens(pid, proc_root="/proc"):
    try:
        with open(os.path.join(proc_root, str(pid), "cmdline"), "rb") as fh:
            raw = fh.read()
    except OSError:
        return []
    if not raw:
        return []
    return [part.decode("utf-8", "ignore") for part in raw.rstrip(b"\0").split(b"\0")]


def find_matching_pids(target_path, proc_root="/proc", self_pid=None):
    if self_pid is None:
        self_pid = os.getpid()
    matched = []
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return matched
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == self_pid:
            continue
        tokens = read_cmdline_tokens(pid, proc_root=proc_root)
        if matches_target(tokens, target_path):
            matched.append(pid)
    matched.sort()
    return matched


def pid_exited(pid, proc_root="/proc"):
    proc_dir = os.path.join(proc_root, str(pid))
    if not os.path.exists(proc_dir):
        return True
    stat_path = os.path.join(proc_dir, "stat")
    try:
        with open(stat_path, "r", encoding="utf-8", errors="ignore") as fh:
            stat_txt = fh.read()
    except OSError:
        return True
    idx = stat_txt.rfind(")")
    if idx != -1:
        rest = stat_txt[idx + 1 :].split()
        if rest and rest[0] in ("Z", "X"):
            return True
    return False


def _wait_for_exit(pids, timeout, proc_root="/proc"):
    deadline = time.monotonic() + max(0.0, timeout)
    remaining = set(pids)
    while remaining:
        for pid in list(remaining):
            if pid_exited(pid, proc_root=proc_root):
                remaining.remove(pid)
        if not remaining or time.monotonic() >= deadline:
            break
        time.sleep(POLL_INTERVAL)
    return remaining


def stop_pids(
    target_path,
    pids,
    term_timeout=DEFAULT_TERM_TIMEOUT,
    kill_timeout=DEFAULT_KILL_TIMEOUT,
    proc_root="/proc",
):
    alive = []
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
            alive.append(pid)
        except ProcessLookupError:
            print("STOPPED %s pid=%s" % (target_path, pid))
        except PermissionError as exc:
            print("FAILED %s pid=%s (%s)" % (target_path, pid, exc), file=sys.stderr)
            return False

    remaining = _wait_for_exit(alive, term_timeout, proc_root=proc_root)
    for pid in alive:
        if pid not in remaining:
            print("STOPPED %s pid=%s" % (target_path, pid))

    if remaining:
        still_alive = []
        for pid in sorted(remaining):
            try:
                os.kill(pid, signal.SIGKILL)
                still_alive.append(pid)
            except ProcessLookupError:
                print("STOPPED %s pid=%s" % (target_path, pid))
            except PermissionError as exc:
                print("FAILED %s pid=%s (%s)" % (target_path, pid, exc), file=sys.stderr)
                return False

        remaining = _wait_for_exit(still_alive, kill_timeout, proc_root=proc_root)
        for pid in still_alive:
            if pid not in remaining:
                print("STOPPED %s pid=%s (SIGKILL)" % (target_path, pid))

    if remaining:
        for pid in sorted(remaining):
            print("FAILED %s pid=%s (still alive)" % (target_path, pid), file=sys.stderr)
        return False
    return True


def main(argv=None):
    args = sys.argv[1:] if argv is None else list(argv)
    if len(args) != 1 or not args[0].strip():
        print("Usage: deck_cycle.py <daemon_abs_path>", file=sys.stderr)
        return 2

    target_path = args[0].strip()
    pids = find_matching_pids(target_path)
    if not pids:
        print("NO MATCH %s" % target_path, file=sys.stderr)
        return 1

    ok = stop_pids(target_path, pids)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
