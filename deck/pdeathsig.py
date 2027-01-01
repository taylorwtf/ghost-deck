#!/usr/bin/env python3
"""Linux PR_SET_PDEATHSIG helper and fork-safe exec wrapper.

Usage as a wrapper command:
    python3 pdeathsig.py --sig <signum> --ppid <parent_pid> -- <cmd> [args...]

Sets prctl(PR_SET_PDEATHSIG, sig) in the fresh child process, verifies that
os.getppid() still matches expected_ppid (closing the fork-to-prctl race),
and replaces the process image in-place via os.execvp so PR_SET_PDEATHSIG is
preserved across exec without using fork-unsafe Python preexec_fn callbacks.
"""
import ctypes
import errno
import os
import shutil
import sys

PR_SET_PDEATHSIG = 1


class ParentExitedError(RuntimeError):
    """Raised when the expected parent process exited before prctl completed."""


def _load_libc_prctl():
    last_exc = None
    for name in ("libc.so.6", None):
        try:
            libc = ctypes.CDLL(name, use_errno=True)
            prctl = libc.prctl
            prctl.argtypes = [
                ctypes.c_int,
                ctypes.c_ulong,
                ctypes.c_ulong,
                ctypes.c_ulong,
                ctypes.c_ulong,
            ]
            prctl.restype = ctypes.c_int
            return prctl
        except (OSError, AttributeError) as exc:
            last_exc = exc
    raise OSError(errno.ENOSYS, "prctl unavailable: %s" % last_exc)


def set_pdeathsig(
    sig,
    expected_ppid=None,
    prctl_fn=None,
    getppid_fn=None,
    platform=None,
):
    """Configure Linux PR_SET_PDEATHSIG and guard against parent-exit races.

    Returns True when PR_SET_PDEATHSIG was configured, or False on non-Linux
    platforms when no custom prctl_fn is injected.
    Raises ParentExitedError if expected_ppid is given and os.getppid() no
    longer matches after prctl() returns.
    """
    sig_num = int(sig)
    plat = sys.platform if platform is None else platform

    if prctl_fn is None:
        if not plat.startswith("linux"):
            return False
        prctl = _load_libc_prctl()
        rc = prctl(PR_SET_PDEATHSIG, sig_num, 0, 0, 0)
        if rc != 0:
            err = ctypes.get_errno() or errno.EINVAL
            raise OSError(err, os.strerror(err))
    else:
        rc = prctl_fn(PR_SET_PDEATHSIG, sig_num, 0, 0, 0)
        if rc != 0:
            raise OSError(errno.EINVAL, "prctl(PR_SET_PDEATHSIG) failed: rc=%r" % (rc,))

    if expected_ppid is not None:
        ppid = (os.getppid if getppid_fn is None else getppid_fn)()
        if ppid != int(expected_ppid):
            raise ParentExitedError(
                "parent %d exited before PR_SET_PDEATHSIG (current ppid=%d)"
                % (int(expected_ppid), ppid)
            )
    return True


def _validate_executable(exe, cwd=None):
    """Synchronously validate target executable so spawn errors match Popen."""
    if not exe:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), exe)
    has_sep = os.path.sep in exe or (os.altsep is not None and os.altsep in exe)
    if has_sep:
        check_path = exe
        if cwd is not None and not os.path.isabs(exe):
            check_path = os.path.join(cwd, exe)
        if not os.path.exists(check_path):
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), exe)
        if os.path.isdir(check_path) or not os.access(check_path, os.X_OK):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), exe)
    else:
        if shutil.which(exe) is None:
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), exe)


def wrap_command(
    cmd,
    sig,
    parent_pid=None,
    python_bin=None,
    helper_path=None,
    platform=None,
    cwd=None,
):
    """Wrap cmd with the fork-safe pdeathsig exec helper on Linux hosts.

    On non-Linux hosts returns list(cmd) unchanged after validating cmd[0].
    """
    cmd_list = list(cmd)
    if not cmd_list:
        raise ValueError("cmd must not be empty")
    _validate_executable(cmd_list[0], cwd=cwd)

    plat = sys.platform if platform is None else platform
    if not plat.startswith("linux"):
        return cmd_list

    ppid = os.getpid() if parent_pid is None else int(parent_pid)
    py = sys.executable if python_bin is None else python_bin
    helper = os.path.abspath(__file__) if helper_path is None else helper_path
    return [py, helper, "--sig", str(int(sig)), "--ppid", str(ppid), "--"] + cmd_list


def make_preexec(
    sig,
    parent_pid=None,
    prctl_fn=None,
    getppid_fn=None,
    platform=None,
):
    """Return a preexec_fn callback that sets PR_SET_PDEATHSIG for single-threaded callers.

    Returns None on non-Linux hosts when no custom prctl_fn is supplied.
    Multithreaded callers (such as lte_watch.py) must use wrap_command() instead
    to avoid running Python callbacks between fork() and exec().
    """
    plat = sys.platform if platform is None else platform
    if prctl_fn is None and not plat.startswith("linux"):
        return None

    sig_num = int(sig)
    expected_ppid = os.getpid() if parent_pid is None else int(parent_pid)
    # Resolve libc prctl in the parent before fork so the child does no dynamic
    # library loading after fork.
    resolved_prctl = _load_libc_prctl() if prctl_fn is None else prctl_fn

    def _preexec():
        try:
            set_pdeathsig(
                sig_num,
                expected_ppid=expected_ppid,
                prctl_fn=resolved_prctl,
                getppid_fn=getppid_fn,
                platform=plat,
            )
        except ParentExitedError:
            os._exit(128 + (sig_num & 0x7F))

    return _preexec


def _parse_argv(argv):
    sig = None
    ppid = None
    idx = 0
    n = len(argv)
    while idx < n:
        tok = argv[idx]
        if tok == "--":
            idx += 1
            break
        if tok == "--sig" and idx + 1 < n:
            sig = int(argv[idx + 1])
            idx += 2
        elif tok == "--ppid" and idx + 1 < n:
            ppid = int(argv[idx + 1])
            idx += 2
        else:
            raise ValueError("unexpected argument: %r" % (tok,))
    target_cmd = argv[idx:]
    if sig is None or not target_cmd:
        raise ValueError("usage: pdeathsig.py --sig <num> [--ppid <pid>] -- <cmd> [args...]")
    return sig, ppid, target_cmd


def main(argv=None, prctl_fn=None, getppid_fn=None, execvp_fn=None, platform=None):
    args = sys.argv[1:] if argv is None else list(argv)
    try:
        sig, ppid, target_cmd = _parse_argv(args)
    except ValueError as exc:
        sys.stderr.write("pdeathsig: %s\n" % exc)
        return 2

    try:
        set_pdeathsig(
            sig,
            expected_ppid=ppid,
            prctl_fn=prctl_fn,
            getppid_fn=getppid_fn,
            platform=platform,
        )
    except ParentExitedError:
        return 128 + (sig & 0x7F)
    except OSError as exc:
        sys.stderr.write("pdeathsig: failed to set PR_SET_PDEATHSIG: %s\n" % exc)
        return 1

    exec_fn = os.execvp if execvp_fn is None else execvp_fn
    try:
        exec_fn(target_cmd[0], target_cmd)
    except OSError as exc:
        sys.stderr.write("pdeathsig: exec failed for %s: %s\n" % (target_cmd[0], exc))
        return 127
    return 0


if __name__ == "__main__":
    sys.exit(main())
