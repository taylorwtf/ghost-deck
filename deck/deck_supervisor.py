#!/usr/bin/env python3
# deck_supervisor.py — sole hardened chroot supervisor; relaunch any dead deck
# daemon within ~20s with fail-closed root trust verification.
# Verifies REAL interpreter processes via /proc/*/cmdline so boot sh -c
# wrappers can never mask a dead daemon (v1 sh bug, live-verified 2026-11-28).
import os
import socket
import stat
import struct
import subprocess
import sys
import time
import urllib.request

DECK = "/root/deck"
LOG_DIR = os.path.join(DECK, "logs")
LOG = os.path.join(LOG_DIR, "deck.log")
LEGACY_BLE_POLL = "/data/local/ble_poll.sh"
PYTHON_BIN = "/usr/bin/python3"
AM_BIN = "/system/bin/am"
KIOSK_PACKAGE = "com.local.deckkiosk"
KIOSK_ACTIVITY = "com.local.deckkiosk/.MainActivity"
SHELL_BASENAMES = ("sh", "bash", "ash", "dash")

# Canonical registry of all supervised daemons and services.
# Each entry defines:
#   name: short identifier for logging
#   kind: "python", "shell", or "kiosk"
#   rel_path: path relative to DECK (for python and shell entries)
#   optional: True if absence is expected on some deployments
#   package / activity: Android component info (for kiosk entry)
DAEMON_REGISTRY = (
    {"name": "deck_server", "kind": "python", "rel_path": "deck_server.py", "optional": False},
    {"name": "rf_collector", "kind": "python", "rel_path": "rf_collector.py", "optional": False},
    {"name": "rf_watchdog", "kind": "python", "rel_path": "rf_watchdog.py", "optional": False},
    {"name": "lte_watch", "kind": "python", "rel_path": "lte/lte_watch.py", "optional": False},
    {"name": "lte_decode", "kind": "python", "rel_path": "lte_decode.py", "optional": False},
    {"name": "modem_log", "kind": "python", "rel_path": "modem_log.py", "optional": False},
    {"name": "gnss_log", "kind": "python", "rel_path": "gnss_log.py", "optional": False},
    {"name": "usb_pull", "kind": "python", "rel_path": "usb_pull.py", "optional": False},
    {"name": "talk_ptt", "kind": "python", "rel_path": "talk_ptt.py", "optional": False},
    {"name": "ble_poll", "kind": "shell", "rel_path": "ble_poll.sh", "optional": True},
    {
        "name": "deckkiosk",
        "kind": "kiosk",
        "package": KIOSK_PACKAGE,
        "activity": KIOSK_ACTIVITY,
        "optional": True,
    },
)

DAEMONS = [
    os.path.join(DECK, entry["rel_path"])
    for entry in DAEMON_REGISTRY
    if entry["kind"] == "python"
]


def verify_trusted_dir(path, expected_uid=0):
    """Fail-closed lstat check: real directory, non-symlink, owned by expected_uid, not group/world-writable."""
    if not path:
        return False, "empty directory path"
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False, "directory %s does not exist" % path
    except OSError as exc:
        return False, "failed to stat directory %s: %s" % (path, exc)

    if stat.S_ISLNK(st.st_mode):
        return False, "directory %s is a symlink" % path
    if not stat.S_ISDIR(st.st_mode):
        return False, "directory %s is not a directory" % path
    if st.st_uid != expected_uid:
        return False, "directory %s owned by uid %d (expected %d)" % (
            path, st.st_uid, expected_uid
        )
    mode = stat.S_IMODE(st.st_mode)
    if (mode & 0o022) != 0:
        return False, "directory %s has unsafe mode %04o (group/world-writable)" % (
            path, mode
        )
    return True, ""


def _dir_chain(parent, base_dir=None):
    """Return directory paths from base_dir down to parent (inclusive)."""
    if not base_dir:
        return [parent]
    norm_base = os.path.normpath(base_dir)
    norm_parent = os.path.normpath(parent)
    chain = [norm_parent]
    cur = norm_parent
    while cur != norm_base:
        nxt = os.path.dirname(cur)
        if nxt == cur:
            # parent is not under base_dir; verify base_dir too
            chain.append(norm_base)
            break
        chain.append(nxt)
        cur = nxt
    chain.reverse()
    return chain


def verify_trusted_script(script_path, expected_uid=0, base_dir=None):
    """Fail-closed lstat check on parent dir(s) and script file."""
    if not script_path:
        return False, "empty script path"

    parent = os.path.dirname(script_path)
    if not parent:
        return False, "parent empty directory path"

    for d in _dir_chain(parent, base_dir=base_dir):
        ok, err = verify_trusted_dir(d, expected_uid=expected_uid)
        if not ok:
            return False, "parent %s" % err

    try:
        st = os.lstat(script_path)
    except FileNotFoundError:
        return False, "script %s does not exist" % script_path
    except OSError as exc:
        return False, "failed to stat script %s: %s" % (script_path, exc)

    if stat.S_ISLNK(st.st_mode):
        return False, "script %s is a symlink" % script_path
    if not stat.S_ISREG(st.st_mode):
        return False, "script %s is not a regular file" % script_path
    if st.st_uid != expected_uid:
        return False, "script %s owned by uid %d (expected %d)" % (
            script_path, st.st_uid, expected_uid
        )
    mode = stat.S_IMODE(st.st_mode)
    if (mode & 0o022) != 0:
        return False, "script %s has unsafe mode %04o (group/world-writable)" % (
            script_path, mode
        )
    return True, ""


def verify_trusted_log(log_path, expected_uid=0):
    """Fail-closed lstat check on log parent directory and log file (if present)."""
    if not log_path:
        return False, "empty log path"

    parent = os.path.dirname(log_path)
    if not parent:
        return False, "log parent empty directory path"

    ok, err = verify_trusted_dir(parent, expected_uid=expected_uid)
    if not ok:
        return False, "log parent %s" % err

    try:
        st = os.lstat(log_path)
    except FileNotFoundError:
        return True, ""
    except OSError as exc:
        return False, "failed to stat log %s: %s" % (log_path, exc)

    if stat.S_ISLNK(st.st_mode):
        return False, "log %s is a symlink" % log_path
    if not stat.S_ISREG(st.st_mode):
        return False, "log %s is not a regular file" % log_path
    if st.st_uid != expected_uid:
        return False, "log %s owned by uid %d (expected %d)" % (
            log_path, st.st_uid, expected_uid
        )
    mode = stat.S_IMODE(st.st_mode)
    if (mode & 0o022) != 0:
        return False, "log %s has unsafe mode %04o (group/world-writable)" % (
            log_path, mode
        )
    return True, ""


def prepare_log_dir(deck_dir=DECK, log_dir=LOG_DIR, expected_uid=0):
    """Verify deck_dir, create log_dir with 0700 if absent, and verify log_dir."""
    ok, err = verify_trusted_dir(deck_dir, expected_uid=expected_uid)
    if not ok:
        return False, err

    if not os.path.lexists(log_dir):
        try:
            os.mkdir(log_dir, 0o700)
            os.chmod(log_dir, 0o700)
        except OSError as exc:
            return False, "failed to create log directory %s: %s" % (log_dir, exc)

    return verify_trusted_dir(log_dir, expected_uid=expected_uid)


def open_trusted_log(deck_dir=DECK, log_dir=LOG_DIR, log_path=LOG, expected_uid=0):
    """Verify and open log_path with O_NOFOLLOW + fstat verification."""
    ok, err = prepare_log_dir(deck_dir=deck_dir, log_dir=log_dir, expected_uid=expected_uid)
    if not ok:
        return None, err

    ok, err = verify_trusted_log(log_path, expected_uid=expected_uid)
    if not ok:
        return None, err

    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW

    try:
        fd = os.open(log_path, flags, 0o600)
    except OSError as exc:
        return None, "failed to open log %s: %s" % (log_path, exc)

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return None, "log %s is not a regular file" % log_path
        if st.st_uid != expected_uid:
            os.close(fd)
            return None, "log %s owned by uid %d (expected %d)" % (
                log_path, st.st_uid, expected_uid
            )
        mode = stat.S_IMODE(st.st_mode)
        if (mode & 0o022) != 0:
            os.close(fd)
            return None, "log %s has unsafe mode %04o (group/world-writable)" % (
                log_path, mode
            )
        return os.fdopen(fd, "a", encoding="utf-8", errors="replace"), ""
    except OSError as exc:
        try:
            os.close(fd)
        except OSError:
            pass
        return None, "failed to fstat log %s: %s" % (log_path, exc)


def log_msg(msg, deck_dir=DECK, log_dir=LOG_DIR, log_path=LOG, expected_uid=0, stderr_stream=None):
    """Write a line to the verified log file, or fall back to stderr (never /data/local/deck.log)."""
    stream = stderr_stream if stderr_stream is not None else sys.stderr
    lf, _err = open_trusted_log(
        deck_dir=deck_dir,
        log_dir=log_dir,
        log_path=log_path,
        expected_uid=expected_uid,
    )
    if lf is not None:
        try:
            lf.write(msg + "\n")
            lf.flush()
            return True
        except OSError:
            pass
        finally:
            try:
                lf.close()
            except OSError:
                pass
    try:
        stream.write(msg + "\n")
        stream.flush()
    except OSError:
        pass
    return False


def check_ble_poll_target(ble_script, legacy_ble=LEGACY_BLE_POLL, expected_uid=0, base_dir=None):
    """Validate ble_poll.sh target; refuse legacy /data/local/ble_poll.sh with a migration warning."""
    if not os.path.lexists(ble_script):
        if legacy_ble and os.path.lexists(legacy_ble):
            return (
                False,
                "legacy %s detected; migrate to %s (root:root 0700) — refusing to execute from /data/local"
                % (legacy_ble, ble_script),
            )
        return False, "script %s does not exist" % ble_script
    return verify_trusted_script(ble_script, expected_uid=expected_uid, base_dir=base_dir)


def _read_proc_argv(proc_root="/proc"):
    """Yield (pid_int, argv_list) for every readable numeric PID under proc_root."""
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return
    for pid in entries:
        if not pid.isdigit():
            continue
        cmdline_path = os.path.join(proc_root, pid, "cmdline")
        try:
            with open(cmdline_path, "rb") as fh:
                raw = fh.read()
        except OSError:
            continue
        if not raw:
            continue
        parts = raw.split(b"\x00")
        while parts and parts[-1] == b"":
            parts.pop()
        if not parts:
            continue
        argv = [p.decode("utf-8", "replace") for p in parts]
        yield int(pid), argv


def _matches_entry(argv, entry, deck_dir=DECK):
    """Return True if parsed /proc/<pid>/cmdline argv is the real process for entry."""
    if not argv:
        return False
    kind = entry["kind"]
    if kind == "python":
        target = os.path.join(deck_dir, entry["rel_path"])
        return (
            len(argv) >= 3
            and argv[0] == PYTHON_BIN
            and argv[1] == "-u"
            and argv[2] == target
        )
    if kind == "shell":
        target = os.path.join(deck_dir, entry["rel_path"])
        if argv[0] == target:
            return True
        return (
            len(argv) >= 2
            and os.path.basename(argv[0]) in SHELL_BASENAMES
            and argv[1] == target
        )
    if kind == "kiosk":
        pkg = entry["package"]
        return argv[0] == pkg
    return False


def is_daemon_alive(entry, deck_dir=DECK, proc_root="/proc"):
    """Check /proc/*/cmdline for a real running process matching entry."""
    for _pid, argv in _read_proc_argv(proc_root=proc_root):
        if _matches_entry(argv, entry, deck_dir=deck_dir):
            return True
    return False


def alive(path, proc_root="/proc"):
    """Compatibility helper: return True if /usr/bin/python3 -u <path> is running."""
    for _pid, argv in _read_proc_argv(proc_root=proc_root):
        if len(argv) >= 3 and argv[0] == PYTHON_BIN and argv[1] == "-u" and argv[2] == path:
            return True
    return False


def _shell_bin():
    if os.access("/system/bin/sh", os.X_OK):
        return "/system/bin/sh"
    return "/bin/sh"


def _spawn_with_trusted_log(cmd, deck_dir=DECK, log_dir=LOG_DIR, log_path=LOG, expected_uid=0, popen_fn=None):
    """Spawn cmd in a new session with stdout/stderr routed to verified log (or DEVNULL if untrusted)."""
    popen = popen_fn if popen_fn is not None else subprocess.Popen
    lf, _err = open_trusted_log(
        deck_dir=deck_dir,
        log_dir=log_dir,
        log_path=log_path,
        expected_uid=expected_uid,
    )
    if lf is not None:
        try:
            proc = popen(
                cmd,
                stdout=lf,
                stderr=lf,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
            return proc
        finally:
            try:
                lf.close()
            except OSError:
                pass
    return popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )


def supervise_once(
    registry=DAEMON_REGISTRY,
    deck_dir=DECK,
    log_dir=None,
    log_path=None,
    legacy_ble=LEGACY_BLE_POLL,
    expected_uid=0,
    proc_root="/proc",
    am_bin=AM_BIN,
    popen_fn=None,
    run_fn=None,
    stderr_stream=None,
):
    """Run one supervision pass across all registered daemons and services."""
    if log_dir is None:
        log_dir = os.path.join(deck_dir, "logs")
    if log_path is None:
        log_path = os.path.join(log_dir, "deck.log")

    def _log(message):
        log_msg(
            message,
            deck_dir=deck_dir,
            log_dir=log_dir,
            log_path=log_path,
            expected_uid=expected_uid,
            stderr_stream=stderr_stream,
        )

    for entry in registry:
        kind = entry["kind"]
        if is_daemon_alive(entry, deck_dir=deck_dir, proc_root=proc_root):
            continue

        if kind == "python":
            script_path = os.path.join(deck_dir, entry["rel_path"])
            ok, err = verify_trusted_script(
                script_path, expected_uid=expected_uid, base_dir=deck_dir
            )
            if not ok:
                _log("[SUP] REFUSED %s: %s" % (script_path, err))
                continue
            try:
                proc = _spawn_with_trusted_log(
                    [PYTHON_BIN, "-u", script_path],
                    deck_dir=deck_dir,
                    log_dir=log_dir,
                    log_path=log_path,
                    expected_uid=expected_uid,
                    popen_fn=popen_fn,
                )
                _log("[SUP] relaunched %s pid=%d" % (script_path, proc.pid))
            except Exception as exc:
                _log("[SUP] ERROR launching %s: %s" % (script_path, exc))

        elif kind == "shell":
            script_path = os.path.join(deck_dir, entry["rel_path"])
            ok, err = check_ble_poll_target(
                script_path,
                legacy_ble=legacy_ble,
                expected_uid=expected_uid,
                base_dir=deck_dir,
            )
            if not ok:
                _log("[SUP] REFUSED %s: %s" % (script_path, err))
                continue
            try:
                proc = _spawn_with_trusted_log(
                    [_shell_bin(), script_path],
                    deck_dir=deck_dir,
                    log_dir=log_dir,
                    log_path=log_path,
                    expected_uid=expected_uid,
                    popen_fn=popen_fn,
                )
                _log("[SUP] relaunched %s pid=%d" % (script_path, proc.pid))
            except Exception as exc:
                _log("[SUP] ERROR launching %s: %s" % (script_path, exc))

        elif kind == "kiosk":
            if not am_bin or not os.access(am_bin, os.X_OK):
                continue
            runner = run_fn if run_fn is not None else subprocess.run
            try:
                runner(
                    [am_bin, "start", "-n", entry["activity"]],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                )
                _log("[SUP] kiosk relaunch requested for %s" % entry["package"])
            except Exception as exc:
                _log("[SUP] kiosk relaunch failed for %s: %s" % (entry["package"], exc))


def sntp(deck_dir=DECK, log_dir=LOG_DIR, log_path=LOG, expected_uid=0):
    """Best-effort clock discipline: correct system time if >2s off."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(5)
            s.sendto(b"\x1b" + 47 * b"\0", ("129.6.1.1", 123))
            d = s.recv(1024)
        t = struct.unpack("!11I", d[40:84])[10] - 2208988800
        if abs(t - time.time()) > 2:
            subprocess.call(["/bin/date", "-u", "-s", "@%d" % int(t)])
            log_msg(
                "[SUP] NTP step to %d" % int(t),
                deck_dir=deck_dir,
                log_dir=log_dir,
                log_path=log_path,
                expected_uid=expected_uid,
            )
    except Exception:
        pass


def _read_deck_token():
    tok = os.environ.get("DECK_AUTH_TOKEN", "").strip()
    if tok:
        return tok
    tf = os.environ.get("DECK_TOKEN_FILE", os.path.join(DECK, "deck_token"))
    try:
        with open(tf, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except Exception:
        return ""


def daily_export():
    try:
        headers = {"Content-Type": "application/json"}
        tok = _read_deck_token()
        if tok:
            headers["Authorization"] = "Bearer " + tok
        req = urllib.request.Request(
            "http://127.0.0.1:8400/api/action",
            data=b'{"action":"export"}',
            headers=headers,
            method="POST",
        )
        urllib.request.urlopen(req, timeout=15).read()
    except Exception:
        pass


def main_loop():
    ok, err = prepare_log_dir(deck_dir=DECK, log_dir=LOG_DIR, expected_uid=0)
    if not ok:
        sys.stderr.write("[SUP] WARNING: log dir %s untrusted: %s\n" % (LOG_DIR, err))
        sys.stderr.flush()

    last_sntp = 0.0
    last_export_day = None

    while True:
        supervise_once()
        now = time.time()
        if now - last_sntp > 1800:
            last_sntp = now
            sntp()
        day = time.strftime("%Y%m%d")
        if time.strftime("%H%M") < "0010" and last_export_day != day:
            last_export_day = day
            daily_export()
        time.sleep(20)


if __name__ == "__main__":
    main_loop()
