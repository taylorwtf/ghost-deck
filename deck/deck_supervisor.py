#!/usr/bin/env python3
# deck_supervisor.py — sole chroot daemon supervisor; relaunch any dead deck
# daemon within ~20s using a single /proc snapshot and in-process os.lstat
# trust checks (zero steady-state shell forks).
# Verifies REAL interpreter processes via /proc/*/cmdline so boot sh -c
# wrappers can never mask a dead daemon (v1 sh bug, live-verified 2026-11-28).
import json, math, os, shutil, signal, socket, stat, struct, subprocess, sys, tempfile, threading, time
import urllib.error
import urllib.request

DECK = os.environ.get("DECK_DIR", "/root/deck")
LOG_DIR = os.environ.get("DECK_LOG_DIR", os.path.join(DECK, "logs"))
LOG = os.environ.get("DECK_LOG_FILE", os.path.join(LOG_DIR, "deck.log"))
KMSG = os.environ.get("DECK_KMSG", "/dev/kmsg")
LOG_MAX_BYTES = int(os.environ.get("DECK_LOG_MAX_BYTES", str(2 * 1024 * 1024)))
LOG_MAX_BACKUPS = int(os.environ.get("DECK_LOG_MAX_BACKUPS", "3"))
LOG_ROTATE_LOCK_STALE_SECS = int(os.environ.get("LOG_ROTATE_LOCK_STALE_SECS", "30"))
LOG_ROTATE_LOCK_WAIT_SECS = float(os.environ.get("LOG_ROTATE_LOCK_WAIT_SECS", "5"))
EXPECTED_UID = int(os.environ.get("DECK_EXPECTED_UID", "0"))

SNTP_DEFAULT_HOST = "129.6.1.1"
SNTP_DEFAULT_PORT = 123
SNTP_DEFAULT_TIMEOUT = 2.0
_NTP_EPOCH_OFFSET = 2208988800


def _parse_sntp_port(raw, default=SNTP_DEFAULT_PORT):
    if raw is None:
        return default
    try:
        port = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if 1 <= port <= 65535:
        return port
    return default


def _parse_positive_timeout(raw, default):
    if raw is None:
        return default
    try:
        timeout = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if math.isfinite(timeout) and timeout > 0:
        return timeout
    return default


def _parse_sntp_timeout(raw, default=SNTP_DEFAULT_TIMEOUT):
    return _parse_positive_timeout(raw, default=default)


def _parse_positive_int(raw, default):
    if raw is None:
        return default
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if val > 0:
        return val
    return default


SNTP_HOST = os.environ.get("DECK_SNTP_HOST", SNTP_DEFAULT_HOST).strip()
SNTP_PORT = _parse_sntp_port(os.environ.get("DECK_SNTP_PORT"), default=SNTP_DEFAULT_PORT)
SNTP_TIMEOUT = _parse_sntp_timeout(
    os.environ.get("DECK_SNTP_TIMEOUT"), default=SNTP_DEFAULT_TIMEOUT
)

PYTHON_BIN = "/usr/bin/python3"
ANDROID_SYSTEM_BIN = "/system/bin"
SH_BIN = "/system/bin/sh"
AM_BIN = "/system/bin/am"
INPUT_BIN = "/system/bin/input"
KEYCODE_SLEEP = "223"
ANDROID_CMD_DEFAULT_TIMEOUT = 10.0
ANDROID_CMD_TIMEOUT = _parse_positive_timeout(
    os.environ.get("DECK_ANDROID_CMD_TIMEOUT"),
    default=ANDROID_CMD_DEFAULT_TIMEOUT,
)
ANDROID_CMD_MAX_STDERR = 240
KIOSK_PKG = "com.local.deckkiosk"
KIOSK_ACTIVITY = "com.local.deckkiosk/.MainActivity"
LEGACY_BLE_POLL = "/data/local/ble_poll.sh"

BATTERY_CAPACITY_PATH = os.environ.get(
    "DECK_BATTERY_CAPACITY_PATH", "/sys/class/power_supply/battery/capacity"
)
BATTERY_SHED_UI_PCT = 15
BATTERY_SHED_DAEMONS_PCT = 8
BATTERY_RESTORE_PCT = 22

INPUT_DEVICES_PATH = os.environ.get(
    "DECK_INPUT_DEVICES_PATH", "/proc/bus/input/devices"
)
INPUT_DEV_DIR = os.environ.get("DECK_INPUT_DEV_DIR", "/dev/input")
SENSOR_NAME_PATTERNS = (
    "accel",
    "gyro",
    "light",
    "als",
    "magn",
    "compass",
    "prox",
    "prs",
)

CORE_DAEMON_REL = (
    "deck_server.py",
    "rf_collector.py",
    "lte/lte_watch.py",
    "lte_decode.py",
    "rf_watchdog.py",
    "usb_pull.py",
    "modem_log.py",
    "gnss_log.py",
    "scout_ingest.py",
    "talk_ptt.py",
)

SHED_DAEMON_REL = (
    "lte_decode.py",
    "modem_log.py",
    "gnss_log.py",
    "scout_ingest.py",
    "talk_ptt.py",
    "sensor_daemon.py",
    "lab/wifi_motion_lab.py",
)


def verify_trusted_dir(path, expected_uid=0):
    """Verify a directory is not a symlink, exists as a dir, is owned by expected_uid,
    and is neither group-writable nor world-writable (in-process os.lstat, fail-closed)."""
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
    if expected_uid is not None and st.st_uid != expected_uid:
        return False, "directory %s owned by uid %d (expected %d)" % (
            path, st.st_uid, expected_uid)
    mode = stat.S_IMODE(st.st_mode)
    if (mode & 0o022) != 0:
        return False, "directory %s has unsafe mode %04o (group/world-writable)" % (
            path, mode)
    return True, ""


def verify_trusted_script(script_path, expected_uid=0):
    """Verify a script and its parent directory are not symlinks, script is a regular file,
    both are owned by expected_uid, and neither is group-writable or world-writable."""
    if not script_path:
        return False, "empty script path"
    parent = os.path.dirname(script_path)
    ok, err = verify_trusted_dir(parent, expected_uid=expected_uid)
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
    if expected_uid is not None and st.st_uid != expected_uid:
        return False, "script %s owned by uid %d (expected %d)" % (
            script_path, st.st_uid, expected_uid)
    mode = stat.S_IMODE(st.st_mode)
    if (mode & 0o022) != 0:
        return False, "script %s has unsafe mode %04o (group/world-writable)" % (
            script_path, mode)
    return True, ""


def verify_trusted_log(log_path, expected_uid=0):
    """Verify log file path (and parent directory) is safe to append to."""
    if not log_path:
        return False, "empty log path"
    parent = os.path.dirname(log_path)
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
    if expected_uid is not None and st.st_uid != expected_uid:
        return False, "log %s owned by uid %d (expected %d)" % (
            log_path, st.st_uid, expected_uid)
    mode = stat.S_IMODE(st.st_mode)
    if (mode & 0o022) != 0:
        return False, "log %s has unsafe mode %04o (group/world-writable)" % (
            log_path, mode)
    return True, ""


def check_ble_poll_target(ble_script, legacy_ble=LEGACY_BLE_POLL, expected_uid=0):
    """Validate ble_poll.sh target; refuse legacy /data/local/ble_poll.sh with a migration warning."""
    if not ble_script:
        return False, "empty ble script path"
    if not os.path.lexists(ble_script):
        if legacy_ble and os.path.lexists(legacy_ble):
            return False, (
                "legacy %s detected; migrate to %s (root:root 0700)"
                " — refusing to execute from /data/local"
            ) % (legacy_ble, ble_script)
        return False, "script %s does not exist" % ble_script
    return verify_trusted_script(ble_script, expected_uid=expected_uid)


def verify_trusted_pycache(base_dir, expected_uid=0):
    """Verify optional __pycache__ directory, all contained entries, and any direct .pyc files."""
    if not base_dir:
        return False, "empty directory path"
    cache_dir = os.path.join(base_dir, "__pycache__")
    if os.path.lexists(cache_dir):
        ok, err = verify_trusted_dir(cache_dir, expected_uid=expected_uid)
        if not ok:
            return False, "pycache %s" % err
        try:
            cache_entries = sorted(os.listdir(cache_dir))
        except OSError as exc:
            return False, "failed to list pycache %s: %s" % (cache_dir, exc)
        for name in cache_entries:
            entry_path = os.path.join(cache_dir, name)
            ok, err = verify_trusted_script(entry_path, expected_uid=expected_uid)
            if not ok:
                return False, "pycache %s" % err
    try:
        base_entries = sorted(os.listdir(base_dir))
    except OSError as exc:
        return False, "failed to list directory %s: %s" % (base_dir, exc)
    for name in base_entries:
        if not name.endswith(".pyc"):
            continue
        pyc_path = os.path.join(base_dir, name)
        ok, err = verify_trusted_script(pyc_path, expected_uid=expected_uid)
        if not ok:
            return False, "bytecode %s" % err
    return True, ""


def check_wifi_motion_lab_target(lab_script, expected_uid=0):
    """Validate optional deck/lab/wifi_motion_lab.py target behind full trust checks."""
    if not lab_script:
        return False, "empty lab script path"
    lab_dir = os.path.dirname(lab_script)
    deck_dir = os.path.dirname(lab_dir)
    repo_root = os.path.dirname(deck_dir) or ("." if deck_dir else "")

    ok, err = verify_trusted_dir(repo_root, expected_uid=expected_uid)
    if not ok:
        return False, "repo root %s" % err
    ok, err = verify_trusted_dir(deck_dir, expected_uid=expected_uid)
    if not ok:
        return False, "deck %s" % err
    ok, err = verify_trusted_dir(lab_dir, expected_uid=expected_uid)
    if not ok:
        return False, "lab %s" % err
    ok, err = verify_trusted_script(lab_script, expected_uid=expected_uid)
    if not ok:
        return False, err

    for mod_path in (
        os.path.join(lab_dir, "runtime.py"),
        os.path.join(lab_dir, "validation.py"),
        os.path.join(lab_dir, "terminal_layout.py"),
        os.path.join(lab_dir, "wifi_sockets.py"),
        os.path.join(deck_dir, "terminal_layout.py"),
    ):
        ok, err = verify_trusted_script(mod_path, expected_uid=expected_uid)
        if not ok:
            return False, err

    for init_path in (
        os.path.join(lab_dir, "__init__.py"),
        os.path.join(deck_dir, "__init__.py"),
    ):
        if os.path.lexists(init_path):
            ok, err = verify_trusted_script(init_path, expected_uid=expected_uid)
            if not ok:
                return False, err

    for cache_base in (lab_dir, deck_dir):
        ok, err = verify_trusted_pycache(cache_base, expected_uid=expected_uid)
        if not ok:
            return False, err

    return True, ""


def has_evdev_sensors(input_devices_path=None, input_dev_dir=None):
    """Return True if /proc/bus/input/devices exposes a readable supported evdev sensor node."""
    target = INPUT_DEVICES_PATH if input_devices_path is None else input_devices_path
    dev_dir = INPUT_DEV_DIR if input_dev_dir is None else input_dev_dir
    if not target or not dev_dir:
        return False
    cur = None
    try:
        with open(target, "r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    cur = None
                elif line.startswith("N: Name="):
                    cur = line[8:].strip('"').lower()
                elif line.startswith("H: Handlers=") and cur:
                    if any(pat in cur for pat in SENSOR_NAME_PATTERNS):
                        handlers = line.split("=", 1)[1].split()
                        for tok in handlers:
                            if tok.startswith("event") and "/" not in tok:
                                node_path = os.path.join(dev_dir, tok)
                                if (
                                    os.path.exists(node_path)
                                    and not os.path.isdir(node_path)
                                    and os.access(node_path, os.R_OK)
                                ):
                                    return True
                    cur = None
    except OSError:
        return False
    return False


def is_sensor_daemon_enabled(
    base_deck,
    expected_uid=0,
    enable_sensor_daemon=None,
    input_devices_path=None,
    input_dev_dir=None,
):
    """Determine whether sensor_daemon.py should be supervised (override or evdev capability)."""
    if enable_sensor_daemon is not None:
        if enable_sensor_daemon:
            return True, ""
        return False, "disabled via explicit override"
    env_raw = os.environ.get("DECK_ENABLE_SENSOR_DAEMON")
    if env_raw == "1":
        return True, ""
    if env_raw == "0":
        return False, "disabled via DECK_ENABLE_SENSOR_DAEMON=0"
    sensor_flag = os.path.join(base_deck, ".enable_sensor_daemon")
    if verify_trusted_script(sensor_flag, expected_uid=expected_uid)[0]:
        return True, ""
    if has_evdev_sensors(
        input_devices_path=input_devices_path,
        input_dev_dir=input_dev_dir,
    ):
        return True, ""
    return False, "no matching evdev sensors"


def ensure_log_dir(log_path=None, expected_uid=None):
    """Ensure the parent log directory exists with mode 0700 and refuse symlinks.
    When expected_uid is set, also enforce full owner/mode trust checks."""
    path = log_path or LOG
    log_dir = os.path.dirname(path)
    if log_dir:
        if os.path.islink(log_dir):
            raise OSError("log directory is a symlink: %s" % log_dir)
        if not os.path.exists(log_dir):
            if expected_uid is not None:
                parent_of_log_dir = os.path.dirname(log_dir)
                if parent_of_log_dir:
                    ok, err = verify_trusted_dir(parent_of_log_dir, expected_uid=expected_uid)
                    if not ok:
                        raise OSError(err)
            os.makedirs(log_dir, mode=0o700, exist_ok=True)
            os.chmod(log_dir, 0o700)
        elif not os.path.isdir(log_dir):
            raise OSError("log directory is not a directory: %s" % log_dir)
    if os.path.islink(path):
        raise OSError("log file is a symlink: %s" % path)
    if expected_uid is not None:
        ok, err = verify_trusted_log(path, expected_uid=expected_uid)
        if not ok:
            raise OSError(err)
    return path


def _open_log_append(path):
    """Open a log file for append with O_NOFOLLOW and 0600 creation mode."""
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        return os.fdopen(fd, "a", encoding="utf-8")
    except Exception:
        os.close(fd)
        raise


PROC_UPTIME_PATH = "/proc/uptime"
PROC_BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"
PROC_ROOT = "/proc"


def _is_valid_boot_id(val):
    """Return True if val is a non-empty ASCII boot ID token other than '-'."""
    return (
        bool(val)
        and val != "-"
        and all(ch.isascii() and (ch.isalnum() or ch in "._-") for ch in val)
    )


def _read_boot_id():
    """Read kernel boot ID from PROC_BOOT_ID_PATH; return None if unavailable."""
    try:
        with open(PROC_BOOT_ID_PATH, "r", encoding="utf-8", errors="replace") as fh:
            val = fh.read(128).strip()
        if _is_valid_boot_id(val):
            return val
    except OSError:
        pass
    return None


def _read_monotonic_uptime():
    """Read monotonic uptime seconds from /proc/uptime; fall back to time.monotonic()."""
    try:
        with open(PROC_UPTIME_PATH, "r", encoding="utf-8") as fh:
            parts = fh.read().strip().split()
        if parts:
            val = float(parts[0])
            if math.isfinite(val) and val >= 0.0:
                return val
    except (OSError, ValueError):
        pass
    return time.monotonic()


def _pid_is_alive(pid):
    """Return True if pid is live and non-zombie, False if dead/zombie, None if indeterminate."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return None
    # Check /proc/<pid>/stat to avoid treating a zombie/dead process as live
    try:
        with open(
            os.path.join(PROC_ROOT, str(pid), "stat"),
            "r",
            encoding="utf-8",
            errors="replace",
        ) as fh:
            stat_txt = fh.read()
        rparen = stat_txt.rfind(")")
        if rparen != -1:
            fields = stat_txt[rparen + 1 :].split()
            if fields and fields[0] in ("Z", "X"):
                return False
    except OSError:
        pass
    return True


def _generate_rotate_lock_token():
    """Return a unique whitespace-free ownership token for a lock acquisition."""
    try:
        return os.urandom(8).hex()
    except OSError:
        return "%d.%d" % (os.getpid(), time.monotonic_ns())


def _read_owner_parts(owner_path):
    """Read whitespace-separated fields from owner_path with O_NOFOLLOW; return None on failure."""
    if os.path.islink(owner_path):
        return None
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    try:
        fd = os.open(owner_path, os.O_RDONLY | nofollow)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        chunks = []
        total = 0
        while total < 4096:
            data = os.read(fd, 512)
            if not data:
                break
            chunks.append(data)
            total += len(data)
        raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
        return raw.split() if raw else []
    except OSError:
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _rotate_lock_is_stale(lock_dir, stale_secs, now=None):
    """Return True if lock_dir is from a prior boot, owner is dead/zombie, or lock age exceeds stale_secs."""
    cur_mono = _read_monotonic_uptime() if now is None else float(now)
    owner_path = os.path.join(lock_dir, "owner")
    parts = _read_owner_parts(owner_path)
    pid_alive = None

    if parts:
        # 4-field format: "<pid> <monotonic_sec> <token> <boot_id>"
        if len(parts) >= 4 and _is_valid_boot_id(parts[3]):
            cur_boot_id = _read_boot_id()
            if cur_boot_id is not None and parts[3] != cur_boot_id:
                return True

        try:
            owner_pid = int(parts[0])
        except ValueError:
            owner_pid = 0
        if owner_pid > 0:
            pid_alive = _pid_is_alive(owner_pid)
            if pid_alive is False:
                return True

        # 3- or 4-field format: "<pid> <monotonic_sec> <token> [<boot_id>]"
        if len(parts) >= 3:
            try:
                owner_mono = float(parts[1])
                if math.isfinite(owner_mono) and owner_mono >= 0.0:
                    if owner_mono > (cur_mono + 1.0):
                        return True
                    return (cur_mono - owner_mono) >= stale_secs
            except ValueError:
                pass
            if pid_alive is True:
                return False
        elif len(parts) == 2 and pid_alive is True:
            # Legacy 2-field "<pid> <epoch_sec>": live PID is respected; only fall back
            # to directory age when PID liveness cannot be determined.
            return False

    # Fallback for missing/corrupt owner file or indeterminate PID liveness: directory age
    try:
        st = os.lstat(lock_dir)
        if (time.time() - st.st_mtime) >= stale_secs:
            return True
    except OSError:
        return False
    return False


def _acquire_rotate_lock(log_path, stale_secs=None, wait_secs=None):
    """Acquire cross-process atomic mkdir lock beside log_path; recover stale locks safely."""
    stale = LOG_ROTATE_LOCK_STALE_SECS if stale_secs is None else float(stale_secs)
    wait = LOG_ROTATE_LOCK_WAIT_SECS if wait_secs is None else float(wait_secs)
    if stale <= 0:
        stale = 30.0
    if wait < 0:
        wait = 0.0

    lock_dir = "%s.rotate.lock" % log_path
    if os.path.islink(lock_dir):
        return None

    deadline = time.monotonic() + wait
    attempt = 0
    while True:
        if os.path.islink(lock_dir):
            return None
        try:
            os.mkdir(lock_dir, 0o700)
            try:
                os.chmod(lock_dir, 0o700)
            except OSError:
                pass
            owner_path = os.path.join(lock_dir, "owner")
            token = _generate_rotate_lock_token()
            mono_sec = int(_read_monotonic_uptime())
            boot_id = _read_boot_id() or "-"
            try:
                fd = os.open(
                    owner_path,
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                )
                try:
                    os.fchmod(fd, 0o600)
                    os.write(
                        fd,
                        ("%d %d %s %s\n" % (os.getpid(), mono_sec, token, boot_id)).encode("ascii"),
                    )
                finally:
                    os.close(fd)
            except OSError:
                pass
            return (lock_dir, token)
        except FileExistsError:
            if os.path.islink(lock_dir) or not os.path.isdir(lock_dir):
                return None
            if _rotate_lock_is_stale(lock_dir, stale):
                attempt += 1
                reclaim = "%s.reclaim.%d.%d" % (lock_dir, os.getpid(), attempt)
                try:
                    os.rename(lock_dir, reclaim)
                except OSError:
                    pass
                else:
                    shutil.rmtree(reclaim, ignore_errors=True)
                    continue
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.05)
        except OSError:
            return None


def _release_rotate_lock(lock_dir, expected_pid=None, expected_token=None):
    """Release lock_dir only if owner file is not a symlink and matches pid + token."""
    if not lock_dir or os.path.islink(lock_dir) or not os.path.isdir(lock_dir):
        return False
    if expected_pid is None:
        expected_pid = os.getpid()
    if not expected_token:
        return False

    owner_path = os.path.join(lock_dir, "owner")
    parts = _read_owner_parts(owner_path)
    if not parts or len(parts) < 3:
        return False
    if parts[0] != str(expected_pid) or parts[2] != str(expected_token):
        return False

    release_path = "%s.release.%s.%s" % (lock_dir, expected_pid, expected_token)
    if os.path.islink(release_path):
        return False
    try:
        os.rename(lock_dir, release_path)
    except OSError:
        return False
    shutil.rmtree(release_path, ignore_errors=True)
    return True


def _copy_file_nofollow_0600(src_path, dst_path):
    """Copy src_path to a new 0600 dst_path with O_NOFOLLOW; clean up dst_path on error."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    src_fd = os.open(src_path, os.O_RDONLY | nofollow)
    dst_fd = -1
    try:
        dst_fd = os.open(
            dst_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow,
            0o600,
        )
        while True:
            chunk = os.read(src_fd, 65536)
            if not chunk:
                break
            view = memoryview(chunk)
            written = 0
            while written < len(view):
                n = os.write(dst_fd, view[written:])
                if n <= 0:
                    raise OSError("short write copying %s to %s" % (src_path, dst_path))
                written += n
        os.fchmod(dst_fd, 0o600)
    except OSError:
        if dst_fd >= 0:
            try:
                os.close(dst_fd)
            except OSError:
                pass
            dst_fd = -1
        try:
            if not os.path.islink(dst_path) and os.path.lexists(dst_path):
                os.unlink(dst_path)
        except OSError:
            pass
        raise
    finally:
        if dst_fd >= 0:
            os.close(dst_fd)
        os.close(src_fd)


def rotate_log(
    log_path=None,
    max_bytes=None,
    max_backups=None,
    lock_stale_secs=None,
    lock_wait_secs=None,
):
    """Copy-truncate rotation guarded by a shared cross-process mkdir lock."""
    path = log_path or LOG
    limit = LOG_MAX_BYTES if max_bytes is None else max_bytes
    backups = LOG_MAX_BACKUPS if max_backups is None else max_backups

    if limit <= 0 or os.path.islink(path) or not os.path.isfile(path):
        return False

    try:
        size = os.path.getsize(path)
    except OSError:
        return False

    if size < limit:
        return False

    lock_handle = _acquire_rotate_lock(
        path,
        stale_secs=lock_stale_secs,
        wait_secs=lock_wait_secs,
    )
    if lock_handle is None:
        return False
    lock_dir, lock_token = lock_handle

    try:
        # Re-verify target and re-check size under the lock
        if os.path.islink(path) or not os.path.isfile(path):
            return False
        try:
            size = os.path.getsize(path)
        except OSError:
            return False
        if size < limit:
            return False

        if backups > 0:
            first = "%s.1" % path
            if os.path.islink(first):
                return False

            tmp_path = "%s.1.tmp.%d.%d" % (path, os.getpid(), time.monotonic_ns())
            try:
                _copy_file_nofollow_0600(path, tmp_path)
            except OSError:
                return False

            try:
                if os.path.islink(first):
                    os.unlink(tmp_path)
                    return False

                oldest = "%s.%d" % (path, backups)
                if os.path.lexists(oldest) and not os.path.islink(oldest):
                    os.unlink(oldest)
                for i in range(backups - 1, 0, -1):
                    src = "%s.%d" % (path, i)
                    dst = "%s.%d" % (path, i + 1)
                    if os.path.isfile(src) and not os.path.islink(src):
                        if os.path.islink(dst):
                            continue
                        os.replace(src, dst)
                os.replace(tmp_path, first)
            except OSError:
                try:
                    if not os.path.islink(tmp_path) and os.path.lexists(tmp_path):
                        os.unlink(tmp_path)
                except OSError:
                    pass
                return False

        os.truncate(path, 0)
        return True
    finally:
        _release_rotate_lock(lock_dir, expected_pid=os.getpid(), expected_token=lock_token)


def kmsg_fallback(msg, kmsg_path=None):
    """Best-effort fallback to /dev/kmsg (tagged [ghost-deck]), then stderr."""
    target = KMSG if kmsg_path is None else kmsg_path
    text = msg.rstrip("\n")
    if target:
        flags = (
            os.O_WRONLY
            | os.O_APPEND
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        fd = -1
        try:
            fd = os.open(target, flags)
            st = os.fstat(fd)
            if stat.S_ISCHR(st.st_mode) or stat.S_ISREG(st.st_mode):
                payload = ("[ghost-deck] %s\n" % text).encode("utf-8")
                if os.write(fd, payload) == len(payload):
                    return True
        except (BlockingIOError, OSError):
            pass
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
    try:
        sys.stderr.write("%s\n" % text)
        sys.stderr.flush()
    except OSError:
        pass
    return False


def write_log(
    msg,
    log_path=None,
    max_bytes=None,
    max_backups=None,
    kmsg_path=None,
    expected_uid=None,
):
    """Append and flush a supervisor log line with copy-truncate rotation and kmsg/stderr fallback."""
    line = msg if msg.endswith("\n") else msg + "\n"
    try:
        path = ensure_log_dir(log_path, expected_uid=expected_uid)
        rotate_log(path, max_bytes=max_bytes, max_backups=max_backups)
        with _open_log_append(path) as lf:
            lf.write(line)
            lf.flush()
            try:
                os.fsync(lf.fileno())
            except OSError:
                pass
        return True
    except OSError:
        kmsg_fallback(msg, kmsg_path=kmsg_path)
        return False


def open_daemon_log(
    log_path=None,
    max_bytes=None,
    max_backups=None,
    kmsg_path=None,
    expected_uid=None,
):
    """Open the unified log file for a spawned daemon, or fall back gracefully."""
    try:
        path = ensure_log_dir(log_path, expected_uid=expected_uid)
        rotate_log(path, max_bytes=max_bytes, max_backups=max_backups)
        return _open_log_append(path)
    except OSError as exc:
        kmsg_fallback(
            "[SUP] failed to open log %s: %s" % (log_path or LOG, exc),
            kmsg_path=kmsg_path,
        )
        return None


def _log(msg):
    write_log("[SUP] %s" % msg, expected_uid=EXPECTED_UID)


def sntp(log_fn=None):
    """Best-effort clock discipline: correct system time if >2s off."""
    def emit(msg):
        if log_fn is None:
            _log(msg)
        else:
            log_fn("[SUP] %s" % msg)

    host = os.environ.get("DECK_SNTP_HOST", SNTP_HOST).strip()
    if not host:
        return False
    port = _parse_sntp_port(os.environ.get("DECK_SNTP_PORT"), default=SNTP_PORT)
    timeout = _parse_sntp_timeout(
        os.environ.get("DECK_SNTP_TIMEOUT"), default=SNTP_TIMEOUT
    )
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(timeout)
            s.sendto(b"\x1b" + 47 * b"\0", (host, port))
            d = s.recv(1024)
        if len(d) < 48:
            emit("NTP sync error: truncated packet (%d bytes)" % len(d))
            return False
        if d[1] == 0:
            emit("NTP sync error: invalid stratum 0")
            return False
        t = struct.unpack("!I", d[40:44])[0] - _NTP_EPOCH_OFFSET
        if t <= 0:
            emit("NTP sync error: invalid transmit timestamp (%d)" % t)
            return False
        if abs(t - time.time()) > 2:
            rc = subprocess.call(["/bin/date", "-u", "-s", "@%d" % int(t)])
            if rc == 0:
                emit("NTP step to %d" % int(t))
            else:
                emit("NTP step failed: /bin/date exited %d" % rc)
                return False
        return True
    except Exception as exc:
        emit("NTP sync error: %s" % exc)
        return False


def _read_deck_token():
    tok = os.environ.get("DECK_AUTH_TOKEN", "").strip()
    if tok:
        return tok
    tf = os.environ.get("DECK_TOKEN_FILE", os.path.join(DECK, "deck_token"))
    try:
        with open(tf, "r") as fh:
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
            headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
        data = json.loads(raw.decode("utf-8", "replace"))
        if isinstance(data, dict) and data.get("ok") is True:
            errors = data.get("errors")
            if errors or data.get("complete") is False:
                _log("daily_export partial errors: %s" % json.dumps(errors or {})[:200])
                return False
            return True
        _log("daily_export failed: %s" % raw.decode("utf-8", "replace")[:200])
        return False
    except Exception as e:
        _log("daily_export error: %s" % e)
        return False


HEALTH_STATE_FILE = os.environ.get(
    "DECK_SUPERVISOR_HEALTH_FILE", os.path.join(LOG_DIR, "supervisor-health.json")
)
SUPERVISOR_BACKOFF_BASE = _parse_positive_timeout(
    os.environ.get("DECK_SUPERVISOR_BACKOFF_BASE"), default=20.0
)
SUPERVISOR_BACKOFF_MAX = _parse_positive_timeout(
    os.environ.get("DECK_SUPERVISOR_BACKOFF_MAX"), default=300.0
)
SUPERVISOR_DEGRADED_THRESHOLD = _parse_positive_int(
    os.environ.get("DECK_SUPERVISOR_DEGRADED_THRESHOLD"), default=3
)
SUPERVISOR_HUNG_THRESHOLD = _parse_positive_int(
    os.environ.get("DECK_SUPERVISOR_HUNG_THRESHOLD"), default=6
)
DECK_SERVER_PROBE_URL = os.environ.get(
    "DECK_SERVER_PROBE_URL", "http://127.0.0.1:8400/api/version"
)
DECK_SERVER_PROBE_TIMEOUT = _parse_positive_timeout(
    os.environ.get("DECK_SERVER_PROBE_TIMEOUT"), default=2.0
)
DECK_SERVER_PROBE_FAIL_THRESHOLD = _parse_positive_int(
    os.environ.get("DECK_SERVER_PROBE_FAIL_THRESHOLD"), default=3
)
HEALTH_STATUS_ORDER = {
    "HEALTHY": 0,
    "RETRYING": 1,
    "DEGRADED": 2,
    "HUNG": 3,
}

last_sntp = 0.0
last_export_day = None
last_export_attempt = None
EXPORT_RETRY_COOLDOWN = 60.0
DAEMONS = [os.path.join(DECK, rel) for rel in CORE_DAEMON_REL]
_REFUSAL_STATE = {}
_BATTERY_SHED_STATE = {"shed_ui": False, "shed_daemons": False}
_TARGET_STATE = {}
_TRACKED_CHILDREN = []
_JOB_LOCK = threading.Lock()
_ACTIVE_JOBS = {}


def read_battery_capacity(path=None):
    """Read battery capacity percentage (0-100) from sysfs; fail safe on missing/invalid input."""
    target = BATTERY_CAPACITY_PATH if path is None else path
    if not target:
        return None, "empty battery capacity path"
    try:
        with open(target, "r", encoding="utf-8") as fh:
            raw = fh.read().strip()
    except OSError as exc:
        return None, "failed to read %s: %s" % (target, exc)
    if not raw or not raw.isdigit():
        return None, "non-numeric battery capacity %r in %s" % (raw, target)
    cap = int(raw)
    if cap < 0 or cap > 100:
        return None, "out-of-range battery capacity %d in %s" % (cap, target)
    return cap, ""


def snapshot_proc(proc_root="/proc"):
    """Read /proc once and return a list of (pid_str, argv_list) tuples."""
    entries = []
    try:
        pids = os.listdir(proc_root)
    except OSError:
        return entries
    for pid in pids:
        if not pid.isdigit():
            continue
        try:
            with open(os.path.join(proc_root, pid, "cmdline"), "rb") as f:
                raw = f.read()
        except OSError:
            continue
        if not raw:
            continue
        parts = raw.rstrip(b"\0").split(b"\0")
        argv = [p.decode("utf-8", "replace") for p in parts]
        entries.append((pid, argv))
    return entries


def find_python_daemon_pids(path, snapshot):
    """Return all PIDs (as ints) whose cmdline matches /usr/bin/python3 -u <path>."""
    pids = []
    for pid, argv in snapshot:
        if len(argv) >= 3 and argv[0] == PYTHON_BIN and argv[1] == "-u" and argv[2] == path:
            try:
                pids.append(int(pid))
            except ValueError:
                continue
    return pids


def is_python_daemon_alive(path, snapshot):
    """Return True only if a real /usr/bin/python3 -u <path> process is in snapshot."""
    return bool(find_python_daemon_pids(path, snapshot))


def alive(path, snapshot=None, proc_root="/proc"):
    """Check whether a real Python interpreter process is running path."""
    if snapshot is None:
        snapshot = snapshot_proc(proc_root)
    return is_python_daemon_alive(path, snapshot)


def is_shell_daemon_alive(script_path, snapshot):
    """Return True only if a shell interpreter is directly executing script_path (not sh -c)."""
    for _pid, argv in snapshot:
        if len(argv) >= 2 and os.path.basename(argv[0]) in ("sh", "bash", "dash", "ash"):
            if argv[1] == script_path:
                return True
    return False


def find_kiosk_pid(package, snapshot):
    """Return the first PID whose argv[0] matches the Android kiosk package name."""
    prefix = package + ":"
    for pid, argv in snapshot:
        if argv and (argv[0] == package or argv[0].startswith(prefix)):
            return pid
    return None


def is_kiosk_alive(package, snapshot):
    return find_kiosk_pid(package, snapshot) is not None


def _record_refusal(key, target, reason, refusal_state, log_fn):
    """Log a refusal once per state change to avoid repeating every 20 seconds."""
    if refusal_state.get(key) != reason:
        refusal_state[key] = reason
        log_fn("[SUP] REFUSED %s: %s" % (target, reason))
        return True
    return False


def _clear_refusal(key, refusal_state):
    refusal_state.pop(key, None)


def _android_cmd_env(base_env=None):
    """Return a subprocess environment with /system/bin on PATH for Android wrappers."""
    env = dict(os.environ if base_env is None else base_env)
    path_val = env.get("PATH", "")
    path_parts = [p for p in path_val.split(os.pathsep) if p]
    if ANDROID_SYSTEM_BIN not in path_parts:
        env["PATH"] = (
            ANDROID_SYSTEM_BIN + os.pathsep + path_val
            if path_val
            else ANDROID_SYSTEM_BIN
        )
    return env


def _format_stderr_snippet(raw, max_chars=ANDROID_CMD_MAX_STDERR):
    if not raw:
        return ""
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", "replace")
    else:
        text = str(raw)
    collapsed = " ".join(text.split())
    if len(collapsed) > max_chars:
        return collapsed[: max(0, max_chars - 3)] + "..."
    return collapsed


def _run_android_cmd(cmd, timeout=None, env=None, max_stderr=ANDROID_CMD_MAX_STDERR):
    """Execute an Android wrapper command with /system/bin on PATH and bounded stderr capture.

    Returns (ok, returncode, err_text).
    """
    cmd_timeout = ANDROID_CMD_TIMEOUT if timeout is None else timeout
    cmd_env = _android_cmd_env(env)
    err_fh = None
    try:
        try:
            err_fh = tempfile.TemporaryFile()
        except OSError:
            err_fh = None
        stderr_target = err_fh if err_fh is not None else subprocess.DEVNULL
        rc = subprocess.call(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=stderr_target,
            stdin=subprocess.DEVNULL,
            env=cmd_env,
            timeout=cmd_timeout,
        )
        err_text = ""
        if err_fh is not None:
            try:
                err_fh.seek(0)
                raw = err_fh.read(max(1024, max_stderr * 4))
                err_text = _format_stderr_snippet(raw, max_chars=max_stderr)
            except OSError:
                err_text = ""
        if rc == 0:
            return True, 0, ""
        if err_text:
            return False, rc, "exit %d: %s" % (rc, err_text)
        return False, rc, "exit %d" % rc
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, None, str(exc)
    finally:
        if err_fh is not None:
            try:
                err_fh.close()
            except OSError:
                pass


def _spawn_daemon(cmd, log_path, kmsg_path, expected_uid, tracked_children=None):
    lf = open_daemon_log(log_path=log_path, kmsg_path=kmsg_path, expected_uid=expected_uid)
    try:
        out = lf if lf is not None else subprocess.DEVNULL
        proc = subprocess.Popen(
            cmd,
            stdout=out,
            stderr=out,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        children = _TRACKED_CHILDREN if tracked_children is None else tracked_children
        children.append(proc)
        return proc
    finally:
        if lf is not None:
            lf.close()


def reap_children(tracked_children=None):
    """Poll retained Popen handles and reap any exited children without blocking."""
    children = _TRACKED_CHILDREN if tracked_children is None else tracked_children
    reaped = []
    alive_children = []
    for proc in list(children):
        try:
            rc = proc.poll()
        except Exception:
            rc = None
        if rc is None:
            alive_children.append(proc)
        else:
            pid = getattr(proc, "pid", None)
            if pid is not None:
                reaped.append(pid)
    children[:] = alive_children

    while True:
        try:
            pid, _status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            break
        except OSError:
            break
        if pid <= 0:
            break
        if pid not in reaped:
            reaped.append(pid)
    return reaped


def _health_status_for_failures(
    failures,
    degraded_threshold=None,
    hung_threshold=None,
):
    degraded = (
        SUPERVISOR_DEGRADED_THRESHOLD
        if degraded_threshold is None
        else max(1, int(degraded_threshold))
    )
    hung = (
        SUPERVISOR_HUNG_THRESHOLD
        if hung_threshold is None
        else max(degraded, int(hung_threshold))
    )
    if failures <= 0:
        return "HEALTHY"
    if failures >= hung:
        return "HUNG"
    if failures >= degraded:
        return "DEGRADED"
    return "RETRYING"


def _compute_backoff_delay(failures, backoff_base=None, backoff_max=None):
    base = SUPERVISOR_BACKOFF_BASE if backoff_base is None else float(backoff_base)
    cap = SUPERVISOR_BACKOFF_MAX if backoff_max is None else float(backoff_max)
    if base <= 0:
        base = 20.0
    if cap < base:
        cap = base
    if failures <= 0:
        return 0.0
    exp = min(int(failures) - 1, 16)
    return min(base * (2 ** exp), cap)


def _get_target_entry(key, target_state):
    entry = target_state.get(key)
    if entry is None:
        entry = {
            "status": "HEALTHY",
            "failures": 0,
            "backoff_secs": 0.0,
            "next_retry_at": 0.0,
            "last_error": "none",
            "launched_since_healthy": False,
            "probe_failures": 0,
        }
        target_state[key] = entry
    return entry


def _target_in_backoff(key, now_ts, target_state):
    entry = target_state.get(key)
    if not entry:
        return False
    return now_ts < float(entry.get("next_retry_at", 0.0))


def _record_target_failure(
    key,
    now_ts,
    reason,
    target_state,
    log_fn,
    backoff_base=None,
    backoff_max=None,
    degraded_threshold=None,
    hung_threshold=None,
):
    entry = _get_target_entry(key, target_state)
    prev_status = entry["status"]
    entry["failures"] = int(entry.get("failures", 0)) + 1
    delay = _compute_backoff_delay(
        entry["failures"], backoff_base=backoff_base, backoff_max=backoff_max
    )
    entry["backoff_secs"] = delay
    entry["next_retry_at"] = now_ts + delay
    entry["last_error"] = " ".join(str(reason or "unknown").split())[:240]
    entry["launched_since_healthy"] = False
    next_status = _health_status_for_failures(
        entry["failures"],
        degraded_threshold=degraded_threshold,
        hung_threshold=hung_threshold,
    )
    entry["status"] = next_status
    if next_status != prev_status or entry["failures"] == 1:
        log_fn(
            "[SUP] health %s->%s target=%s failures=%d backoff=%ds reason=%s"
            % (
                prev_status,
                next_status,
                key,
                entry["failures"],
                int(round(delay)),
                entry["last_error"],
            )
        )
    return entry


def _record_target_healthy(key, target_state, log_fn):
    entry = _get_target_entry(key, target_state)
    prev_status = entry["status"]
    entry["failures"] = 0
    entry["backoff_secs"] = 0.0
    entry["next_retry_at"] = 0.0
    entry["last_error"] = "none"
    entry["launched_since_healthy"] = False
    entry["probe_failures"] = 0
    entry["status"] = "HEALTHY"
    if prev_status != "HEALTHY":
        log_fn("[SUP] health %s->HEALTHY target=%s failures=0" % (prev_status, key))
    return entry


def _clear_target_state(key, target_state):
    target_state.pop(key, None)


def _overall_health_status(target_state):
    worst = "HEALTHY"
    worst_rank = 0
    for entry in target_state.values():
        st = entry.get("status", "HEALTHY")
        rank = HEALTH_STATUS_ORDER.get(st, 0)
        if rank > worst_rank:
            worst_rank = rank
            worst = st
    return worst


def write_supervisor_health(
    target_state,
    health_path=None,
    expected_uid=None,
    now=None,
    kmsg_path=None,
):
    """Atomically persist structured supervisor health JSON after trust checks."""
    path = HEALTH_STATE_FILE if health_path is None else health_path
    if not path:
        return False
    uid = EXPECTED_UID if expected_uid is None else expected_uid
    parent = os.path.dirname(path)
    if parent:
        if os.path.islink(parent):
            kmsg_fallback(
                "[SUP] REFUSED supervisor_health (%s): parent directory is a symlink" % path,
                kmsg_path=kmsg_path,
            )
            return False
        if not os.path.exists(parent):
            grandparent = os.path.dirname(parent)
            if grandparent:
                ok_gp, err_gp = verify_trusted_dir(grandparent, expected_uid=uid)
                if not ok_gp:
                    kmsg_fallback(
                        "[SUP] REFUSED supervisor_health (%s): %s" % (path, err_gp),
                        kmsg_path=kmsg_path,
                    )
                    return False
            try:
                os.makedirs(parent, mode=0o700, exist_ok=True)
                os.chmod(parent, 0o700)
            except OSError as exc:
                kmsg_fallback(
                    "[SUP] ERROR supervisor_health mkdir %s: %s" % (parent, exc),
                    kmsg_path=kmsg_path,
                )
                return False
        ok_dir, err_dir = verify_trusted_dir(parent, expected_uid=uid)
        if not ok_dir:
            kmsg_fallback(
                "[SUP] REFUSED supervisor_health (%s): %s" % (path, err_dir),
                kmsg_path=kmsg_path,
            )
            return False

    ok_file, err_file = verify_trusted_log(path, expected_uid=uid)
    if not ok_file:
        kmsg_fallback(
            "[SUP] REFUSED supervisor_health (%s): %s" % (path, err_file),
            kmsg_path=kmsg_path,
        )
        return False

    ts = time.time() if now is None else float(now)
    updated_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
    targets_payload = {}
    for key in sorted(target_state.keys()):
        entry = target_state[key]
        targets_payload[key] = {
            "status": entry.get("status", "HEALTHY"),
            "failures": int(entry.get("failures", 0)),
            "backoff_secs": float(entry.get("backoff_secs", 0.0)),
            "next_retry_at": float(entry.get("next_retry_at", 0.0)),
            "probe_failures": int(entry.get("probe_failures", 0)),
            "last_error": entry.get("last_error", "none"),
        }
    payload = {
        "status": _overall_health_status(target_state),
        "updated_utc": updated_utc,
        "targets": targets_payload,
    }
    raw = (json.dumps(payload, sort_keys=True, indent=2) + "\n").encode("utf-8")

    tmp_path = "%s.tmp.%d.%d" % (path, os.getpid(), time.monotonic_ns())
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    try:
        fd = os.open(
            tmp_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow,
            0o600,
        )
        os.fchmod(fd, 0o600)
        view = memoryview(raw)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write to %s" % tmp_path)
            written += n
        try:
            os.fsync(fd)
        except OSError:
            pass
        os.close(fd)
        fd = -1
        os.replace(tmp_path, path)
        return True
    except OSError as exc:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            if not os.path.islink(tmp_path) and os.path.lexists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        kmsg_fallback(
            "[SUP] ERROR failed to persist supervisor_health %s: %s" % (path, exc),
            kmsg_path=kmsg_path,
        )
        return False


def probe_deck_server(url=None, timeout=None):
    """Short-timeout loopback HTTP liveness probe for deck_server.py on port 8400."""
    target_url = DECK_SERVER_PROBE_URL if url is None else url
    probe_timeout = DECK_SERVER_PROBE_TIMEOUT if timeout is None else float(timeout)
    headers = {}
    tok = _read_deck_token()
    if tok:
        headers["Authorization"] = "Bearer " + tok
    req = urllib.request.Request(target_url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=probe_timeout) as resp:
            status = getattr(resp, "status", 200)
            resp.read(256)
        if 200 <= status < 500:
            return True, ""
        return False, "HTTP %d" % status
    except urllib.error.HTTPError as exc:
        # 4xx (e.g. 401 when token is absent) still proves the HTTP server is responsive.
        if 400 <= exc.code < 500:
            return True, ""
        return False, "HTTP %d" % exc.code
    except Exception as exc:
        return False, str(exc)


def _start_background_job(name, fn, *args, **kwargs):
    """Run fn in a bounded daemon thread; at most one active thread per job name."""
    with _JOB_LOCK:
        existing = _ACTIVE_JOBS.get(name)
        if existing is not None and existing.is_alive():
            return False

        def _runner():
            try:
                fn(*args, **kwargs)
            except Exception as exc:
                _log("background job %s error: %s" % (name, exc))
            finally:
                with _JOB_LOCK:
                    if _ACTIVE_JOBS.get(name) is t:
                        _ACTIVE_JOBS.pop(name, None)

        t = threading.Thread(target=_runner, name="sup-" + name, daemon=True)
        _ACTIVE_JOBS[name] = t
        t.start()
        return True


def wait_periodic_jobs(timeout=5.0):
    """Wait up to timeout seconds for active background periodic jobs (primarily for tests)."""
    deadline = time.monotonic() + float(timeout)
    with _JOB_LOCK:
        threads = list(_ACTIVE_JOBS.values())
    for t in threads:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        t.join(timeout=remaining)
    with _JOB_LOCK:
        return not any(t.is_alive() for t in _ACTIVE_JOBS.values())


def _run_daily_export_job(day):
    global last_export_day
    if daily_export():
        with _JOB_LOCK:
            last_export_day = day
        return True
    return False


def maybe_daily_export(now=None, async_job=False):
    global last_export_day, last_export_attempt
    if now is None:
        now = time.time()
    lt = time.localtime(now)
    day = time.strftime("%Y%m%d", lt)
    if time.strftime("%H%M", lt) < "0010" and last_export_day != day:
        if last_export_attempt is None or (now - last_export_attempt) >= EXPORT_RETRY_COOLDOWN:
            if async_job:
                with _JOB_LOCK:
                    existing = _ACTIVE_JOBS.get("daily_export")
                    if existing is not None and existing.is_alive():
                        return False
                    last_export_attempt = now
                return _start_background_job("daily_export", _run_daily_export_job, day)
            last_export_attempt = now
            if daily_export():
                last_export_day = day
                return True
    return False


def _evaluate_battery_shedding(
    base_deck,
    snapshot,
    refusal_state,
    shed_state,
    log_line,
    battery_capacity_path=None,
):
    """Evaluate tiered battery load shedding with in-memory hysteresis (<15 UI, <8 daemons, >=22 restore)."""
    shed_state.setdefault("shed_ui", False)
    shed_state.setdefault("shed_daemons", False)

    cap_path = BATTERY_CAPACITY_PATH if battery_capacity_path is None else battery_capacity_path
    cap, err = read_battery_capacity(cap_path)
    if cap is None:
        _record_refusal("battery_capacity", cap_path or "<battery>", err, refusal_state, log_line)
        return None

    _clear_refusal("battery_capacity", refusal_state)

    shed_ui_cmds = (
        [INPUT_BIN, "keyevent", KEYCODE_SLEEP],
        [AM_BIN, "force-stop", KIOSK_PKG],
    )

    if cap < BATTERY_SHED_UI_PCT and not shed_state["shed_ui"]:
        all_ok = True
        for cmd in shed_ui_cmds:
            cmd_str = " ".join(cmd)
            refusal_key = "battery_shed_ui:" + cmd_str
            ok, _rc, err_text = _run_android_cmd(cmd)
            if ok:
                _clear_refusal(refusal_key, refusal_state)
            else:
                all_ok = False
                _record_refusal(
                    refusal_key,
                    cmd[0],
                    "battery shed_ui command failed (%s): %s" % (cmd_str, err_text),
                    refusal_state,
                    log_line,
                )
        if all_ok:
            shed_state["shed_ui"] = True
            log_line(
                "[SUP] battery cap=%d%% shed_ui: sleep screen + force-stop %s"
                % (cap, KIOSK_PKG)
            )
    elif cap >= BATTERY_SHED_UI_PCT:
        for cmd in shed_ui_cmds:
            _clear_refusal("battery_shed_ui:" + " ".join(cmd), refusal_state)

    if cap < BATTERY_SHED_DAEMONS_PCT and not shed_state["shed_daemons"]:
        shed_state["shed_daemons"] = True
        log_line("[SUP] battery cap=%d%% shed_daemons: %s" % (cap, " ".join(SHED_DAEMON_REL)))
        for rel in SHED_DAEMON_REL:
            daemon_path = os.path.join(base_deck, rel)
            for pid in find_python_daemon_pids(daemon_path, snapshot):
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                except OSError as exc:
                    log_line("[SUP] battery shed_daemons failed SIGTERM %s pid=%d: %s" % (rel, pid, exc))

    if cap >= BATTERY_RESTORE_PCT and (shed_state["shed_ui"] or shed_state["shed_daemons"]):
        shed_state["shed_ui"] = False
        shed_state["shed_daemons"] = False
        log_line("[SUP] battery cap=%d%% restore: resuming kiosk and non-critical daemons" % cap)

    return cap


def _health_fingerprint(target_state):
    return tuple(
        (
            k,
            v.get("status", "HEALTHY"),
            int(v.get("failures", 0)),
            int(v.get("probe_failures", 0)),
            v.get("last_error", "none"),
        )
        for k, v in sorted(target_state.items())
    )


def _normalize_probe_result(result):
    if isinstance(result, tuple) and len(result) >= 2:
        return bool(result[0]), str(result[1] or "")
    ok = bool(result)
    return ok, "" if ok else "probe failed"


def _supervise_python_daemon(
    key,
    script_path,
    cmd,
    snapshot,
    ts,
    tstate,
    rstate,
    children,
    target_log,
    kmsg_path,
    uid,
    log_line,
    verify_fn,
    backoff_base=None,
    backoff_max=None,
    degraded_threshold=None,
    hung_threshold=None,
    probe_fn=None,
    probe_fail_threshold=None,
):
    """Supervise a single Python daemon with optional HTTP liveness probe and backoff."""
    entry = _get_target_entry(key, tstate)

    if is_python_daemon_alive(script_path, snapshot):
        _clear_refusal(key, rstate)
        if probe_fn is not None:
            try:
                ok_probe, probe_err = _normalize_probe_result(probe_fn())
            except Exception as exc:
                ok_probe, probe_err = False, str(exc)
            if ok_probe:
                _record_target_healthy(key, tstate, log_line)
                return
            entry["probe_failures"] = int(entry.get("probe_failures", 0)) + 1
            threshold = (
                DECK_SERVER_PROBE_FAIL_THRESHOLD
                if probe_fail_threshold is None
                else max(1, int(probe_fail_threshold))
            )
            reason = probe_err or "probe timeout"
            log_line(
                "[SUP] probe failed target=%s count=%d/%d: %s"
                % (key, entry["probe_failures"], threshold, reason)
            )
            if entry["probe_failures"] >= threshold:
                pids = find_python_daemon_pids(script_path, snapshot)
                for pid in pids:
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    except OSError as exc:
                        log_line(
                            "[SUP] failed SIGTERM wedged %s pid=%d: %s"
                            % (script_path, pid, exc)
                        )
                log_line(
                    "[SUP] terminated wedged %s pids=%s after %d failed probes"
                    % (script_path, ",".join(str(p) for p in pids), threshold)
                )
                entry["probe_failures"] = 0
                _record_target_failure(
                    key,
                    ts,
                    "http probe failed (%d consecutive): %s" % (threshold, reason),
                    tstate,
                    log_line,
                    backoff_base=backoff_base,
                    backoff_max=backoff_max,
                    degraded_threshold=degraded_threshold,
                    hung_threshold=hung_threshold,
                )
            return
        _record_target_healthy(key, tstate, log_line)
        return

    # Process is missing from /proc. If we spawned it previously and it never
    # survived to a healthy cycle, record a crash failure and enter backoff.
    if entry.get("launched_since_healthy"):
        _record_target_failure(
            key,
            ts,
            "exited after launch",
            tstate,
            log_line,
            backoff_base=backoff_base,
            backoff_max=backoff_max,
            degraded_threshold=degraded_threshold,
            hung_threshold=hung_threshold,
        )
        return

    if _target_in_backoff(key, ts, tstate):
        return

    ok, err = verify_fn(script_path, expected_uid=uid)
    if not ok:
        _record_refusal(key, script_path, err, rstate, log_line)
        _record_target_failure(
            key,
            ts,
            err,
            tstate,
            log_line,
            backoff_base=backoff_base,
            backoff_max=backoff_max,
            degraded_threshold=degraded_threshold,
            hung_threshold=hung_threshold,
        )
        return

    try:
        p = _spawn_daemon(cmd, target_log, kmsg_path, uid, tracked_children=children)
    except OSError as exc:
        err_msg = "spawn failed: %s" % exc
        _record_refusal(key, script_path, err_msg, rstate, log_line)
        _record_target_failure(
            key,
            ts,
            err_msg,
            tstate,
            log_line,
            backoff_base=backoff_base,
            backoff_max=backoff_max,
            degraded_threshold=degraded_threshold,
            hung_threshold=hung_threshold,
        )
        return

    _clear_refusal(key, rstate)
    entry["launched_since_healthy"] = True
    entry["probe_failures"] = 0
    log_line("[SUP] relaunched %s pid=%d" % (script_path, p.pid))


def run_cycle(
    deck_dir=None,
    daemons=None,
    log_path=None,
    kmsg_path=None,
    proc_root="/proc",
    expected_uid=None,
    legacy_ble=LEGACY_BLE_POLL,
    refusal_state=None,
    now=None,
    run_periodic=True,
    kiosk_wait=2.0,
    enable_wifi_motion_lab=None,
    battery_capacity_path=None,
    shed_state=None,
    enable_sensor_daemon=None,
    input_devices_path=None,
    input_dev_dir=None,
    target_state=None,
    tracked_children=None,
    health_state_path=None,
    server_probe=None,
    probe_fail_threshold=None,
    backoff_base=None,
    backoff_max=None,
    degraded_threshold=None,
    hung_threshold=None,
):
    """Execute one supervision cycle using a single /proc snapshot and in-process trust checks."""
    global last_sntp

    base_deck = DECK if deck_dir is None else deck_dir
    target_log = LOG if log_path is None else log_path
    uid = EXPECTED_UID if expected_uid is None else expected_uid
    state = _REFUSAL_STATE if refusal_state is None else refusal_state
    bstate = _BATTERY_SHED_STATE if shed_state is None else shed_state
    tstate = _TARGET_STATE if target_state is None else target_state
    children = _TRACKED_CHILDREN if tracked_children is None else tracked_children
    ts = time.time() if now is None else float(now)

    if health_state_path is None:
        if log_path is None and deck_dir is None:
            target_health_path = HEALTH_STATE_FILE
        elif target_log:
            target_health_path = os.path.join(
                os.path.dirname(target_log), "supervisor-health.json"
            )
        else:
            target_health_path = ""
    else:
        target_health_path = health_state_path

    if daemons is None:
        daemon_list = (
            DAEMONS
            if deck_dir is None
            else [os.path.join(base_deck, rel) for rel in CORE_DAEMON_REL]
        )
    else:
        daemon_list = daemons

    def log_line(msg):
        write_log(msg, log_path=target_log, kmsg_path=kmsg_path, expected_uid=uid)

    prev_health_fp = _health_fingerprint(tstate)

    # Reap any exited child processes before scanning /proc.
    reap_children(children)

    ok_log, _log_err = verify_trusted_log(target_log, expected_uid=uid)
    if ok_log:
        try:
            rotate_log(target_log)
        except OSError:
            pass

    snapshot = snapshot_proc(proc_root)

    # 0. Tiered battery load shedding (in-memory hysteresis; no on-disk flags)
    battery_cap = _evaluate_battery_shedding(
        base_deck=base_deck,
        snapshot=snapshot,
        refusal_state=state,
        shed_state=bstate,
        log_line=log_line,
        battery_capacity_path=battery_capacity_path,
    )
    shed_daemon_paths = {
        os.path.normpath(os.path.join(base_deck, rel)) for rel in SHED_DAEMON_REL
    }

    # Resolve deck_server.py HTTP liveness probe hook.
    # In production (proc_root == "/proc"), default to probe_deck_server();
    # in fake-/proc unit tests without an explicit server_probe, skip live HTTP I/O.
    effective_server_probe = server_probe
    if effective_server_probe is None and proc_root == "/proc":
        effective_server_probe = probe_deck_server

    # 1. Core Python daemons
    for path in daemon_list:
        if bstate.get("shed_daemons") and os.path.normpath(path) in shed_daemon_paths:
            _clear_target_state(path, tstate)
            continue
        probe_for_target = (
            effective_server_probe
            if os.path.basename(path) == "deck_server.py"
            else None
        )
        _supervise_python_daemon(
            key=path,
            script_path=path,
            cmd=[PYTHON_BIN, "-u", path],
            snapshot=snapshot,
            ts=ts,
            tstate=tstate,
            rstate=state,
            children=children,
            target_log=target_log,
            kmsg_path=kmsg_path,
            uid=uid,
            log_line=log_line,
            verify_fn=verify_trusted_script,
            backoff_base=backoff_base,
            backoff_max=backoff_max,
            degraded_threshold=degraded_threshold,
            hung_threshold=hung_threshold,
            probe_fn=probe_for_target,
            probe_fail_threshold=probe_fail_threshold,
        )

    # 2. Optional capability-gated sensor daemon (sensor_daemon.py)
    sensor_script = os.path.join(base_deck, "sensor_daemon.py")
    sensor_enabled, sensor_skip_reason = is_sensor_daemon_enabled(
        base_deck,
        expected_uid=uid,
        enable_sensor_daemon=enable_sensor_daemon,
        input_devices_path=input_devices_path,
        input_dev_dir=input_dev_dir,
    )
    if sensor_enabled:
        if bstate.get("shed_daemons") and os.path.normpath(sensor_script) in shed_daemon_paths:
            _clear_refusal("sensor_daemon", state)
            _clear_target_state("sensor_daemon", tstate)
        else:
            _supervise_python_daemon(
                key="sensor_daemon",
                script_path=sensor_script,
                cmd=[PYTHON_BIN, "-u", sensor_script],
                snapshot=snapshot,
                ts=ts,
                tstate=tstate,
                rstate=state,
                children=children,
                target_log=target_log,
                kmsg_path=kmsg_path,
                uid=uid,
                log_line=log_line,
                verify_fn=verify_trusted_script,
                backoff_base=backoff_base,
                backoff_max=backoff_max,
                degraded_threshold=degraded_threshold,
                hung_threshold=hung_threshold,
            )
    else:
        _record_refusal("sensor_daemon", sensor_script, sensor_skip_reason, state, log_line)
        _clear_target_state("sensor_daemon", tstate)

    # 3. Optional lab daemon: enabled only when explicitly opted in via env or trusted flag file
    if enable_wifi_motion_lab is None:
        env_opt_in = os.environ.get("DECK_ENABLE_WIFI_MOTION_LAB", "0") == "1"
    else:
        env_opt_in = bool(enable_wifi_motion_lab)
    lab_flag = os.path.join(base_deck, "lab", ".enable_wifi_motion_lab")
    lab_opted_in = env_opt_in or verify_trusted_script(lab_flag, expected_uid=uid)[0]
    if lab_opted_in:
        lab_script = os.path.join(base_deck, "lab", "wifi_motion_lab.py")
        if bstate.get("shed_daemons") and os.path.normpath(lab_script) in shed_daemon_paths:
            _clear_refusal("wifi_motion_lab", state)
            _clear_target_state("wifi_motion_lab", tstate)
        else:
            lab_cmd = [PYTHON_BIN, "-u", lab_script]
            if os.environ.get("DECK_WIFI_MOTION_LAB_LOG_SAMPLES", "0") != "1":
                lab_cmd.append("--transitions-only")
            _supervise_python_daemon(
                key="wifi_motion_lab",
                script_path=lab_script,
                cmd=lab_cmd,
                snapshot=snapshot,
                ts=ts,
                tstate=tstate,
                rstate=state,
                children=children,
                target_log=target_log,
                kmsg_path=kmsg_path,
                uid=uid,
                log_line=log_line,
                verify_fn=check_wifi_motion_lab_target,
                backoff_base=backoff_base,
                backoff_max=backoff_max,
                degraded_threshold=degraded_threshold,
                hung_threshold=hung_threshold,
            )
    else:
        _clear_refusal("wifi_motion_lab", state)
        _clear_target_state("wifi_motion_lab", tstate)

    # 4. Optional BLE presence daemon (ble_poll.sh)
    ble_script = os.path.join(base_deck, "ble_poll.sh")
    if is_shell_daemon_alive(ble_script, snapshot):
        _clear_refusal("ble_poll", state)
        _record_target_healthy("ble_poll", tstate, log_line)
    else:
        ble_entry = tstate.get("ble_poll")
        if ble_entry and ble_entry.get("launched_since_healthy"):
            _record_target_failure(
                "ble_poll",
                ts,
                "exited after launch",
                tstate,
                log_line,
                backoff_base=backoff_base,
                backoff_max=backoff_max,
                degraded_threshold=degraded_threshold,
                hung_threshold=hung_threshold,
            )
        elif not _target_in_backoff("ble_poll", ts, tstate):
            ok, err = check_ble_poll_target(ble_script, legacy_ble=legacy_ble, expected_uid=uid)
            if ok:
                try:
                    p = _spawn_daemon(
                        [SH_BIN, ble_script],
                        target_log,
                        kmsg_path,
                        uid,
                        tracked_children=children,
                    )
                except OSError as exc:
                    err_msg = "spawn failed: %s" % exc
                    _record_refusal("ble_poll", ble_script, err_msg, state, log_line)
                    _record_target_failure(
                        "ble_poll",
                        ts,
                        err_msg,
                        tstate,
                        log_line,
                        backoff_base=backoff_base,
                        backoff_max=backoff_max,
                        degraded_threshold=degraded_threshold,
                        hung_threshold=hung_threshold,
                    )
                else:
                    _clear_refusal("ble_poll", state)
                    ble_entry = _get_target_entry("ble_poll", tstate)
                    ble_entry["launched_since_healthy"] = True
                    log_line("[SUP] relaunched ble_poll pid=%d" % p.pid)
            else:
                _record_refusal("ble_poll", ble_script, err, state, log_line)
                if not os.path.lexists(ble_script):
                    _clear_target_state("ble_poll", tstate)

    # 5. Android kiosk app (com.local.deckkiosk)
    suppress_kiosk = bstate.get("shed_ui") or (
        battery_cap is not None and battery_cap < BATTERY_SHED_UI_PCT
    )
    if suppress_kiosk:
        _clear_refusal("kiosk", state)
        _clear_target_state("kiosk", tstate)
    elif is_kiosk_alive(KIOSK_PKG, snapshot):
        _clear_refusal("kiosk", state)
        _record_target_healthy("kiosk", tstate, log_line)
    elif not _target_in_backoff("kiosk", ts, tstate):
        ok, _rc, err_text = _run_android_cmd([AM_BIN, "start", "-n", KIOSK_ACTIVITY])
        if not ok:
            reason = "kiosk launch failed: %s" % err_text
            _record_refusal(
                "kiosk",
                AM_BIN,
                reason,
                state,
                log_line,
            )
            _record_target_failure(
                "kiosk",
                ts,
                reason,
                tstate,
                log_line,
                backoff_base=backoff_base,
                backoff_max=backoff_max,
                degraded_threshold=degraded_threshold,
                hung_threshold=hung_threshold,
            )
        else:
            _clear_refusal("kiosk", state)
            if kiosk_wait and kiosk_wait > 0:
                time.sleep(kiosk_wait)
            kiosk_pid = find_kiosk_pid(KIOSK_PKG, snapshot_proc(proc_root)) or ""
            log_line("[SUP] kiosk check relaunch pid=%s" % kiosk_pid)
            if kiosk_pid:
                _record_target_healthy("kiosk", tstate, log_line)
            else:
                _record_target_failure(
                    "kiosk",
                    ts,
                    "kiosk pid missing after launch",
                    tstate,
                    log_line,
                    backoff_base=backoff_base,
                    backoff_max=backoff_max,
                    degraded_threshold=degraded_threshold,
                    hung_threshold=hung_threshold,
                )

    # 6. Persist structured supervisor health state atomically on change or first write
    if target_health_path:
        cur_health_fp = _health_fingerprint(tstate)
        if cur_health_fp != prev_health_fp or not os.path.exists(target_health_path):
            write_supervisor_health(
                tstate,
                health_path=target_health_path,
                expected_uid=uid,
                now=ts,
                kmsg_path=kmsg_path,
            )

    # 7. Periodic clock discipline and daily export (non-blocking bounded background jobs)
    if run_periodic:
        if ts - last_sntp > 1800:
            if _start_background_job("sntp", sntp, log_fn=log_line):
                last_sntp = ts
        maybe_daily_export(ts, async_job=True)


def main():
    while True:
        run_cycle()
        time.sleep(20)


if __name__ == "__main__":
    main()
