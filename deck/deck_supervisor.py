#!/usr/bin/env python3
"""deck_supervisor.py — single chroot daemon supervisor for Ghost Deck.

Relaunches any dead core daemon, ble_poll.sh, or kiosk activity within ~20s.
Verifies REAL interpreter processes via /proc/*/cmdline so boot sh -c
wrappers can never mask a dead daemon, and enforces fail-closed os.lstat
trust checks before launching scripts or appending to /root/deck/logs/deck.log.
"""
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

PYTHON_BIN = "/usr/bin/python3"
SH_BIN = "/system/bin/sh"
AM_BIN = "/system/bin/am"

BLE_SCRIPT = os.path.join(DECK, "ble_poll.sh")
LEGACY_BLE_SCRIPT = "/data/local/ble_poll.sh"
KIOSK_PKG = "com.local.deckkiosk"
KIOSK_ACTIVITY = "com.local.deckkiosk/.MainActivity"

DAEMONS = [
    "/root/deck/deck_server.py",
    "/root/deck/rf_collector.py",
    "/root/deck/rf_watchdog.py",
    "/root/deck/lte/lte_watch.py",
    "/root/deck/lte_decode.py",
    "/root/deck/usb_pull.py",
    "/root/deck/talk_ptt.py",
    "/root/deck/modem_log.py",
    "/root/deck/gnss_log.py",
    "/root/deck/sensor_daemon.py",
    "/root/deck/rndis_keep.py",
]


def verify_trusted_dir(path, expected_uid=0):
    """Verify a directory is not a symlink, exists as a directory, is owned by
    expected_uid (default 0), and is neither group-writable nor world-writable.
    """
    if not path:
        return False, "empty directory path"
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False, "directory %s does not exist" % path
    except OSError as exc:
        return False, "failed to lstat directory %s: %s" % (path, exc)

    if stat.S_ISLNK(st.st_mode):
        return False, "directory %s is a symlink" % path
    if not stat.S_ISDIR(st.st_mode):
        return False, "directory %s does not exist" % path
    if st.st_uid != expected_uid:
        return False, "directory %s owned by uid %d (expected %d)" % (
            path, st.st_uid, expected_uid
        )
    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o022:
        return False, "directory %s has unsafe mode %04o (group/world-writable)" % (
            path, mode
        )
    return True, ""


def verify_trusted_script(path, expected_uid=0):
    """Verify a script and its parent directory are not symlinks, script is a
    regular file, both are owned by expected_uid (default 0), and neither is
    group-writable or world-writable.
    """
    if not path:
        return False, "empty script path"

    parent = os.path.dirname(path)
    ok, err = verify_trusted_dir(parent, expected_uid)
    if not ok:
        return False, "parent %s" % err

    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False, "script %s is not a regular file" % path
    except OSError as exc:
        return False, "failed to lstat script %s: %s" % (path, exc)

    if stat.S_ISLNK(st.st_mode):
        return False, "script %s is a symlink" % path
    if not stat.S_ISREG(st.st_mode):
        return False, "script %s is not a regular file" % path
    if st.st_uid != expected_uid:
        return False, "script %s owned by uid %d (expected %d)" % (
            path, st.st_uid, expected_uid
        )
    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o022:
        return False, "script %s has unsafe mode %04o (group/world-writable)" % (
            path, mode
        )
    return True, ""


def verify_trusted_log(path, expected_uid=0):
    """Verify log file path (and parent directory) is safe to append to."""
    if not path:
        return False, "empty log path"

    parent = os.path.dirname(path)
    ok, err = verify_trusted_dir(parent, expected_uid)
    if not ok:
        return False, "log parent %s" % err

    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return True, ""
    except OSError as exc:
        return False, "failed to lstat log %s: %s" % (path, exc)

    if stat.S_ISLNK(st.st_mode):
        return False, "log %s is a symlink" % path
    if not stat.S_ISREG(st.st_mode):
        return False, "log %s is not a regular file" % path
    if st.st_uid != expected_uid:
        return False, "log %s owned by uid %d (expected %d)" % (
            path, st.st_uid, expected_uid
        )
    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o022:
        return False, "log %s has unsafe mode %04o (group/world-writable)" % (
            path, mode
        )
    return True, ""


def prepare_log_dir(deck_dir=DECK, log_dir=LOG_DIR, expected_uid=0):
    """Ensure deck_dir is trusted and log_dir exists as a trusted 0700 dir."""
    ok, err = verify_trusted_dir(deck_dir, expected_uid)
    if not ok:
        return False, err

    try:
        os.lstat(log_dir)
    except FileNotFoundError:
        try:
            os.makedirs(log_dir, mode=0o700, exist_ok=True)
            os.chmod(log_dir, 0o700)
        except OSError as exc:
            return False, "failed to create log dir %s: %s" % (log_dir, exc)
    except OSError as exc:
        return False, "failed to lstat log dir %s: %s" % (log_dir, exc)

    return verify_trusted_dir(log_dir, expected_uid)


def open_trusted_log(deck_dir=DECK, log_dir=LOG_DIR, log_path=LOG, expected_uid=0):
    """Open the trusted log file for append using O_NOFOLLOW, or return None."""
    ok, _ = prepare_log_dir(deck_dir=deck_dir, log_dir=log_dir, expected_uid=expected_uid)
    if not ok:
        return None
    ok, _ = verify_trusted_log(log_path, expected_uid=expected_uid)
    if not ok:
        return None

    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(log_path, flags, 0o600)
        return os.fdopen(fd, "a", encoding="utf-8", errors="replace")
    except OSError:
        return None


def log_msg(msg, deck_dir=DECK, log_dir=LOG_DIR, log_path=LOG, expected_uid=0):
    """Append a line to the trusted log file, falling back to stderr if untrusted."""
    lf = open_trusted_log(
        deck_dir=deck_dir,
        log_dir=log_dir,
        log_path=log_path,
        expected_uid=expected_uid,
    )
    if lf is not None:
        with lf:
            lf.write(msg + "\n")
    else:
        sys.stderr.write(msg + "\n")


def check_ble_poll_target(ble_script=BLE_SCRIPT, legacy_ble=LEGACY_BLE_SCRIPT, expected_uid=0):
    """Validate ble_poll.sh target; refuse legacy /data/local/ble_poll.sh with a
    migration warning (no fallback execution).
    """
    try:
        os.lstat(ble_script)
    except FileNotFoundError:
        try:
            os.lstat(legacy_ble)
            return (
                False,
                "legacy %s detected; migrate to %s (root:root 0700) — refusing to execute from /data/local"
                % (legacy_ble, ble_script),
            )
        except OSError:
            return False, "script %s does not exist" % ble_script
    except OSError as exc:
        return False, "failed to lstat script %s: %s" % (ble_script, exc)

    return verify_trusted_script(ble_script, expected_uid=expected_uid)


def _iter_proc_cmdlines(proc_root="/proc"):
    """Yield (pid_int, argv_list) for readable numeric PID entries in proc_root."""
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
        parts = raw.rstrip(b"\0").split(b"\0")
        argv = [p.decode("utf-8", "replace") for p in parts]
        yield int(pid), argv


def alive(path, proc_root="/proc", python_bin=PYTHON_BIN):
    """Return True if an actual python3 -u <path> process is running.

    Parses NUL-delimited /proc/*/cmdline argv so sh -c wrappers and prefix
    collisions cannot mask a dead daemon.
    """
    for _, argv in _iter_proc_cmdlines(proc_root=proc_root):
        if len(argv) >= 3 and argv[0] == python_bin and argv[1] == "-u" and argv[2] == path:
            return True
    return False


def ble_poll_alive(ble_script=BLE_SCRIPT, proc_root="/proc", sh_bin=SH_BIN):
    """Return True if an actual sh <ble_script> process is running."""
    for _, argv in _iter_proc_cmdlines(proc_root=proc_root):
        if len(argv) >= 2 and argv[0] == sh_bin and argv[1] == ble_script:
            return True
    return False


def kiosk_pid(pkg=KIOSK_PKG, proc_root="/proc"):
    """Return the first PID whose /proc/*/cmdline argv[0] matches the kiosk package."""
    for pid, argv in _iter_proc_cmdlines(proc_root=proc_root):
        if argv and argv[0] == pkg:
            return pid
    return None


def sntp(deck_dir=DECK, log_dir=LOG_DIR, log_path=LOG, expected_uid=0):
    """Best-effort clock discipline: correct system time if >2s off."""
    s = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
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
    finally:
        if s is not None:
            try:
                s.close()
            except Exception:
                pass


def _read_deck_token(deck_dir=DECK):
    tok = os.environ.get("DECK_AUTH_TOKEN", "").strip()
    if tok:
        return tok
    tf = os.environ.get("DECK_TOKEN_FILE", os.path.join(deck_dir, "deck_token"))
    try:
        with open(tf, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except Exception:
        return ""


def daily_export(deck_dir=DECK):
    try:
        headers = {"Content-Type": "application/json"}
        tok = _read_deck_token(deck_dir=deck_dir)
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


def _spawn_with_log(cmd, deck_dir=DECK, log_dir=LOG_DIR, log_path=LOG, expected_uid=0):
    """Spawn a detached process with stdout/stderr directed to the trusted log."""
    lf = open_trusted_log(
        deck_dir=deck_dir,
        log_dir=log_dir,
        log_path=log_path,
        expected_uid=expected_uid,
    )
    if lf is not None:
        with lf:
            return subprocess.Popen(
                cmd,
                stdout=lf,
                stderr=lf,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
    return subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )


def supervise_once(
    daemons=None,
    deck_dir=DECK,
    log_dir=LOG_DIR,
    log_path=LOG,
    ble_script=BLE_SCRIPT,
    legacy_ble=LEGACY_BLE_SCRIPT,
    kiosk_pkg=KIOSK_PKG,
    kiosk_activity=KIOSK_ACTIVITY,
    proc_root="/proc",
    expected_uid=0,
    last_sntp=0.0,
    last_export_day=None,
    kiosk_sleep=2,
):
    """Run one supervision pass and return updated (last_sntp, last_export_day)."""
    if daemons is None:
        daemons = DAEMONS

    for path in daemons:
        if not alive(path, proc_root=proc_root):
            ok, err = verify_trusted_script(path, expected_uid=expected_uid)
            if ok:
                try:
                    p = _spawn_with_log(
                        [PYTHON_BIN, "-u", path],
                        deck_dir=deck_dir,
                        log_dir=log_dir,
                        log_path=log_path,
                        expected_uid=expected_uid,
                    )
                    log_msg(
                        "[SUP] relaunched %s pid=%d" % (path, p.pid),
                        deck_dir=deck_dir,
                        log_dir=log_dir,
                        log_path=log_path,
                        expected_uid=expected_uid,
                    )
                except OSError as exc:
                    log_msg(
                        "[SUP] FAILED %s: %s" % (path, exc),
                        deck_dir=deck_dir,
                        log_dir=log_dir,
                        log_path=log_path,
                        expected_uid=expected_uid,
                    )
            else:
                log_msg(
                    "[SUP] REFUSED %s: %s" % (path, err),
                    deck_dir=deck_dir,
                    log_dir=log_dir,
                    log_path=log_path,
                    expected_uid=expected_uid,
                )

    if not ble_poll_alive(ble_script=ble_script, proc_root=proc_root):
        ok, err = check_ble_poll_target(
            ble_script=ble_script,
            legacy_ble=legacy_ble,
            expected_uid=expected_uid,
        )
        if ok:
            try:
                p = _spawn_with_log(
                    [SH_BIN, ble_script],
                    deck_dir=deck_dir,
                    log_dir=log_dir,
                    log_path=log_path,
                    expected_uid=expected_uid,
                )
                log_msg(
                    "[SUP] relaunched ble_poll pid=%d" % p.pid,
                    deck_dir=deck_dir,
                    log_dir=log_dir,
                    log_path=log_path,
                    expected_uid=expected_uid,
                )
            except OSError as exc:
                log_msg(
                    "[SUP] FAILED %s: %s" % (ble_script, exc),
                    deck_dir=deck_dir,
                    log_dir=log_dir,
                    log_path=log_path,
                    expected_uid=expected_uid,
                )
        else:
            log_msg(
                "[SUP] REFUSED %s: %s" % (ble_script, err),
                deck_dir=deck_dir,
                log_dir=log_dir,
                log_path=log_path,
                expected_uid=expected_uid,
            )

    if kiosk_pid(pkg=kiosk_pkg, proc_root=proc_root) is None:
        try:
            subprocess.call(
                [AM_BIN, "start", "-n", kiosk_activity],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass
        if kiosk_sleep:
            time.sleep(kiosk_sleep)
        pid = kiosk_pid(pkg=kiosk_pkg, proc_root=proc_root)
        log_msg(
            "[SUP] kiosk check relaunch pid=%s" % (pid if pid is not None else ""),
            deck_dir=deck_dir,
            log_dir=log_dir,
            log_path=log_path,
            expected_uid=expected_uid,
        )

    now = time.time()
    if now - last_sntp > 1800:
        last_sntp = now
        sntp(
            deck_dir=deck_dir,
            log_dir=log_dir,
            log_path=log_path,
            expected_uid=expected_uid,
        )

    day = time.strftime("%Y%m%d")
    if time.strftime("%H%M") < "0010" and last_export_day != day:
        last_export_day = day
        daily_export(deck_dir=deck_dir)

    return last_sntp, last_export_day


def main():
    ok, err = prepare_log_dir()
    if not ok:
        sys.stderr.write("[SUP] WARNING: log dir %s untrusted: %s\n" % (LOG_DIR, err))

    last_sntp = 0.0
    last_export_day = None
    while True:
        last_sntp, last_export_day = supervise_once(
            last_sntp=last_sntp,
            last_export_day=last_export_day,
        )
        time.sleep(20)


if __name__ == "__main__":
    main()
