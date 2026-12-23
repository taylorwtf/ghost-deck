#!/usr/bin/env python3
# deck_cycle.py <daemon_abs_path> — stop exactly the python proc for one daemon;
# supervisor relaunches within 20s. Never touches boot wrappers or itself.
import os
import signal
import sys

PYTHON_BIN = "/usr/bin/python3"


def _read_proc_argv(cmdline_path):
    """Read and parse a /proc/<pid>/cmdline file into decoded argv tokens."""
    with open(cmdline_path, "rb") as fh:
        raw = fh.read()
    stripped = raw.rstrip(b"\0")
    if not stripped:
        return []
    return [part.decode("utf-8", "replace") for part in stripped.split(b"\0")]


def cycle_daemon(
    path,
    proc_root="/proc",
    self_pid=None,
    kill_fn=None,
    stdout=None,
    stderr=None,
):
    """Send SIGTERM to matching /usr/bin/python3 -u <path> processes.

    Returns the list of PIDs (as ints) that were successfully signaled.
    """
    if self_pid is None:
        self_pid = os.getpid()
    if kill_fn is None:
        kill_fn = os.kill
    if stdout is None:
        stdout = sys.stdout
    if stderr is None:
        stderr = sys.stderr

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
                kill_fn(pid, signal.SIGTERM)
            except ProcessLookupError:
                continue
            except OSError as exc:
                stderr.write("FAILED to stop %s pid=%d: %s\n" % (path, pid, exc))
                continue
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
