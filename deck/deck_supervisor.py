#!/usr/bin/env python3
# deck_supervisor.py — sole chroot daemon supervisor; relaunch any dead deck
# daemon within ~20s using a single /proc snapshot and in-process os.lstat
# trust checks (zero steady-state shell forks).
# Verifies REAL interpreter processes via /proc/*/cmdline so boot sh -c
# wrappers can never mask a dead daemon (v1 sh bug, live-verified 2026-11-28).
import json, math, os, shutil, signal, socket, stat, struct, subprocess, sys, tempfile, time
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

THERMAL_HIGH_WATERMARK_C = _parse_positive_timeout(
    os.environ.get("DECK_THERMAL_HIGH_C"), default=80.0
)
THERMAL_RECOVERY_WATERMARK_C = _parse_positive_timeout(
    os.environ.get("DECK_THERMAL_RECOVERY_C"), default=70.0
)
THERMAL_DEADMAN_SECONDS = _parse_positive_timeout(
    os.environ.get("DECK_THERMAL_DEADMAN_SECONDS"), default=300.0
)
THERMAL_SYS_ROOT = os.environ.get("DECK_THERMAL_SYS_ROOT", "/sys")
THERMAL_PROFILES_REL = os.path.join("lab", "power_profile", "profiles.py")
THERMAL_PROFILE_NAME = "recon_low_heat"
SUPERVISOR_HEALTH_PATH = os.environ.get(
    "DECK_SUPERVISOR_HEALTH_PATH", os.path.join(LOG_DIR, "supervisor_health.json")
)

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


last_sntp = 0.0
last_export_day = None
last_export_attempt = None
EXPORT_RETRY_COOLDOWN = 60.0
DAEMONS = [os.path.join(DECK, rel) for rel in CORE_DAEMON_REL]
_REFUSAL_STATE = {}
_BATTERY_SHED_STATE = {"shed_ui": False, "shed_daemons": False}
_THERMAL_STATE = {
    "throttled": False,
    "active_profile": "baseline",
    "max_temp_c": None,
    "high_watermark_c": THERMAL_HIGH_WATERMARK_C,
    "recovery_watermark_c": THERMAL_RECOVERY_WATERMARK_C,
    "profile_pid": None,
    "last_transition": None,
    "last_transition_ts": None,
    "last_check_ts": None,
    "lock_contended": False,
}
_THERMAL_PROCS = {}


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


def _spawn_daemon(cmd, log_path, kmsg_path, expected_uid, env=None):
    lf = open_daemon_log(log_path=log_path, kmsg_path=kmsg_path, expected_uid=expected_uid)
    try:
        out = lf if lf is not None else subprocess.DEVNULL
        popen_kwargs = {
            "stdout": out,
            "stderr": out,
            "stdin": subprocess.DEVNULL,
            "start_new_session": True,
        }
        if env is not None:
            popen_kwargs["env"] = env
        return subprocess.Popen(cmd, **popen_kwargs)
    finally:
        if lf is not None:
            lf.close()


def maybe_daily_export(now=None):
    global last_export_day, last_export_attempt
    if now is None:
        now = time.time()
    day = time.strftime("%Y%m%d")
    if time.strftime("%H%M") < "0010" and last_export_day != day:
        if last_export_attempt is None or (now - last_export_attempt) >= EXPORT_RETRY_COOLDOWN:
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


def _read_thermal_snapshot(sys_root=None):
    """Read a real-signal thermal snapshot via power_profile.probe.sample_telemetry()."""
    target_sys = THERMAL_SYS_ROOT if sys_root is None else sys_root
    try:
        from deck.lab.power_profile import probe as _pp_probe
    except ImportError:
        try:
            from lab.power_profile import probe as _pp_probe
        except ImportError:
            return None, "power_profile.probe unavailable"
    try:
        snap = _pp_probe.sample_telemetry(sys_root=target_sys)
    except Exception as exc:
        return None, "thermal snapshot failed: %s" % exc
    if not isinstance(snap, dict):
        return None, "invalid thermal snapshot"
    return snap, ""


def _default_profile_lock_path(profile_out_dir=None):
    if profile_out_dir:
        return os.path.join(profile_out_dir, "profiles.lock")
    try:
        from deck.lab.power_profile import DEFAULT_PROFILES_LOCK_PATH
        return DEFAULT_PROFILES_LOCK_PATH
    except ImportError:
        try:
            from lab.power_profile import DEFAULT_PROFILES_LOCK_PATH
            return DEFAULT_PROFILES_LOCK_PATH
        except ImportError:
            return None


def _default_profile_snapshot_path(profile_out_dir=None):
    if profile_out_dir:
        return os.path.join(profile_out_dir, "baseline_snapshot.json")
    try:
        from deck.lab.power_profile import DEFAULT_SNAPSHOT_PATH
        return DEFAULT_SNAPSHOT_PATH
    except ImportError:
        try:
            from lab.power_profile import DEFAULT_SNAPSHOT_PATH
            return DEFAULT_SNAPSHOT_PATH
        except ImportError:
            return None


def _is_profile_lock_held(lock_path):
    """Non-blocking check for whether another process holds the profiles.py flock."""
    if not lock_path:
        return False
    try:
        from deck.lab.runtime import is_lock_held
    except ImportError:
        try:
            from lab.runtime import is_lock_held
        except ImportError:
            return False
    try:
        return bool(is_lock_held(lock_path))
    except OSError:
        return False


def _reap_thermal_procs():
    """Non-blockingly reap any exited supervisor-spawned thermal profile processes."""
    for pid, proc in list(_THERMAL_PROCS.items()):
        try:
            rc = proc.poll()
        except Exception:
            _THERMAL_PROCS.pop(pid, None)
            continue
        if isinstance(rc, int):
            _THERMAL_PROCS.pop(pid, None)


def _evaluate_thermal_throttling(
    base_deck,
    snapshot,
    refusal_state,
    thermal_state,
    log_line,
    log_path=None,
    kmsg_path=None,
    expected_uid=0,
    sys_root=None,
    proc_root="/proc",
    high_watermark_c=None,
    recovery_watermark_c=None,
    deadman_seconds=None,
    profile_lock_path=None,
    profile_out_dir=None,
    profile_snapshot_path=None,
    snapshot_fn=None,
    now=None,
):
    """Evaluate thermal watchdog hysteresis and delegate throttling to profiles.py non-blockingly."""
    ts = time.time() if now is None else float(now)
    high_c = THERMAL_HIGH_WATERMARK_C if high_watermark_c is None else float(high_watermark_c)
    rec_c = (
        THERMAL_RECOVERY_WATERMARK_C
        if recovery_watermark_c is None
        else float(recovery_watermark_c)
    )
    if rec_c > high_c:
        rec_c = high_c
    dm_secs = (
        THERMAL_DEADMAN_SECONDS if deadman_seconds is None else float(deadman_seconds)
    )

    thermal_state.setdefault("throttled", False)
    thermal_state.setdefault("active_profile", "baseline")
    thermal_state.setdefault("max_temp_c", None)
    thermal_state.setdefault("profile_pid", None)
    thermal_state.setdefault("last_transition", None)
    thermal_state.setdefault("last_transition_ts", None)
    thermal_state.setdefault("lock_contended", False)
    thermal_state["high_watermark_c"] = high_c
    thermal_state["recovery_watermark_c"] = rec_c
    thermal_state["last_check_ts"] = round(ts, 3)

    _reap_thermal_procs()

    target_sys = THERMAL_SYS_ROOT if sys_root is None else sys_root
    profiles_script = os.path.join(base_deck, THERMAL_PROFILES_REL)
    running_pids = find_python_daemon_pids(profiles_script, snapshot)

    tracked_pid = thermal_state.get("profile_pid")
    if tracked_pid is not None:
        tracked_alive = tracked_pid in running_pids or tracked_pid in _THERMAL_PROCS
        if not tracked_alive:
            thermal_state["profile_pid"] = None
            tracked_pid = None

    if snapshot_fn is not None:
        try:
            snap = snapshot_fn(sys_root=target_sys)
            snap_err = ""
        except Exception as exc:
            snap = None
            snap_err = "thermal snapshot failed: %s" % exc
    else:
        snap, snap_err = _read_thermal_snapshot(sys_root=target_sys)

    if snap is None:
        if snap_err:
            _record_refusal("thermal_probe", target_sys, snap_err, refusal_state, log_line)
        thermal_state["max_temp_c"] = None
        return None
    _clear_refusal("thermal_probe", refusal_state)

    raw_max = snap.get("max_temp_c")
    max_temp_c = None
    if isinstance(raw_max, (int, float)) and math.isfinite(float(raw_max)):
        max_temp_c = round(float(raw_max), 1)
    thermal_state["max_temp_c"] = max_temp_c
    if max_temp_c is None:
        thermal_state["lock_contended"] = False
        return None

    lock_path = (
        profile_lock_path
        if profile_lock_path is not None
        else _default_profile_lock_path(profile_out_dir=profile_out_dir)
    )
    snap_path = (
        profile_snapshot_path
        if profile_snapshot_path is not None
        else _default_profile_snapshot_path(profile_out_dir=profile_out_dir)
    )

    if max_temp_c >= high_c:
        already_active = thermal_state["throttled"] and tracked_pid is not None
        if not already_active:
            external_running = any(pid != tracked_pid for pid in running_pids)
            if external_running or _is_profile_lock_held(lock_path):
                thermal_state["lock_contended"] = True
                _record_refusal(
                    "thermal_lock",
                    lock_path or profiles_script,
                    "profile lockfile held; skipping thermal throttle",
                    refusal_state,
                    log_line,
                )
                return max_temp_c
            thermal_state["lock_contended"] = False
            _clear_refusal("thermal_lock", refusal_state)

            ok, err = verify_trusted_script(profiles_script, expected_uid=expected_uid)
            if not ok:
                _record_refusal("thermal_profiles", profiles_script, err, refusal_state, log_line)
                return max_temp_c

            cmd = [
                PYTHON_BIN,
                "-u",
                profiles_script,
                "--profile",
                THERMAL_PROFILE_NAME,
                "--deadman-seconds",
                str(dm_secs),
                "--sys-root",
                target_sys,
                "--proc-root",
                proc_root,
            ]
            if profile_out_dir:
                cmd.extend(["--out-dir", profile_out_dir])
            if profile_lock_path:
                cmd.extend(["--lock-path", profile_lock_path])
            if profile_snapshot_path:
                cmd.extend(["--snapshot-path", profile_snapshot_path])

            proc_env = dict(os.environ)
            proc_env["DECK_LAB_POWER_PROFILE"] = "1"
            try:
                p = _spawn_daemon(cmd, log_path, kmsg_path, expected_uid, env=proc_env)
            except OSError as exc:
                _record_refusal(
                    "thermal_profiles",
                    profiles_script,
                    "spawn failed: %s" % exc,
                    refusal_state,
                    log_line,
                )
                return max_temp_c

            _clear_refusal("thermal_profiles", refusal_state)
            _THERMAL_PROCS[p.pid] = p
            thermal_state["throttled"] = True
            thermal_state["active_profile"] = THERMAL_PROFILE_NAME
            thermal_state["profile_pid"] = p.pid
            thermal_state["last_transition"] = "enter_%s" % THERMAL_PROFILE_NAME
            thermal_state["last_transition_ts"] = round(ts, 3)
            log_line(
                "[SUP] thermal max_temp_c=%.1fC >= %.1fC: entering %s pid=%d"
                % (max_temp_c, high_c, THERMAL_PROFILE_NAME, p.pid)
            )
    elif max_temp_c <= rec_c:
        thermal_state["lock_contended"] = False
        _clear_refusal("thermal_lock", refusal_state)
        if thermal_state["throttled"]:
            signaled_any = False
            if tracked_pid is not None:
                try:
                    os.kill(tracked_pid, signal.SIGTERM)
                    signaled_any = True
                except ProcessLookupError:
                    pass
                except OSError as exc:
                    log_line(
                        "[SUP] thermal restore failed SIGTERM pid=%d: %s"
                        % (tracked_pid, exc)
                    )
                _THERMAL_PROCS.pop(tracked_pid, None)

            if (
                not signaled_any
                and snap_path
                and os.path.lexists(snap_path)
                and not _is_profile_lock_held(lock_path)
            ):
                ok, _err = verify_trusted_script(profiles_script, expected_uid=expected_uid)
                if ok:
                    restore_cmd = [
                        PYTHON_BIN,
                        "-u",
                        profiles_script,
                        "--restore",
                        "--sys-root",
                        target_sys,
                        "--proc-root",
                        proc_root,
                    ]
                    if profile_out_dir:
                        restore_cmd.extend(["--out-dir", profile_out_dir])
                    if profile_lock_path:
                        restore_cmd.extend(["--lock-path", profile_lock_path])
                    if profile_snapshot_path:
                        restore_cmd.extend(["--snapshot-path", profile_snapshot_path])
                    proc_env = dict(os.environ)
                    proc_env["DECK_LAB_POWER_PROFILE"] = "1"
                    try:
                        p = _spawn_daemon(
                            restore_cmd, log_path, kmsg_path, expected_uid, env=proc_env
                        )
                        _THERMAL_PROCS[p.pid] = p
                    except OSError as exc:
                        log_line("[SUP] thermal baseline restore spawn failed: %s" % exc)

            thermal_state["throttled"] = False
            thermal_state["active_profile"] = "baseline"
            thermal_state["profile_pid"] = None
            thermal_state["last_transition"] = "restore_baseline"
            thermal_state["last_transition_ts"] = round(ts, 3)
            log_line(
                "[SUP] thermal max_temp_c=%.1fC <= %.1fC: restoring baseline profile"
                % (max_temp_c, rec_c)
            )
    else:
        thermal_state["lock_contended"] = False

    return max_temp_c


def get_supervisor_health(shed_state=None, thermal_state=None, battery_cap=None, now=None):
    """Build a JSON-serializable supervisor health telemetry dictionary."""
    ts = time.time() if now is None else float(now)
    bstate = _BATTERY_SHED_STATE if shed_state is None else shed_state
    tstate = _THERMAL_STATE if thermal_state is None else thermal_state
    return {
        "ts": round(ts, 3),
        "battery": {
            "capacity_pct": battery_cap,
            "shed_ui": bool(bstate.get("shed_ui", False)),
            "shed_daemons": bool(bstate.get("shed_daemons", False)),
        },
        "thermal": {
            "throttled": bool(tstate.get("throttled", False)),
            "active_profile": tstate.get("active_profile", "baseline"),
            "max_temp_c": tstate.get("max_temp_c"),
            "high_watermark_c": tstate.get("high_watermark_c", THERMAL_HIGH_WATERMARK_C),
            "recovery_watermark_c": tstate.get(
                "recovery_watermark_c", THERMAL_RECOVERY_WATERMARK_C
            ),
            "profile_pid": tstate.get("profile_pid"),
            "last_transition": tstate.get("last_transition"),
            "last_transition_ts": tstate.get("last_transition_ts"),
            "last_check_ts": tstate.get("last_check_ts"),
            "lock_contended": bool(tstate.get("lock_contended", False)),
        },
    }


def _write_supervisor_health(health_path, payload, expected_uid=None):
    """Atomically write supervisor health telemetry JSON to a trusted path."""
    if not health_path or os.path.islink(health_path):
        return False
    parent = os.path.dirname(os.path.abspath(health_path))
    if expected_uid is not None:
        ok, _err = verify_trusted_dir(parent, expected_uid=expected_uid)
        if not ok:
            return False
    elif not os.path.isdir(parent) or os.path.islink(parent):
        return False

    tmp_path = "%s.tmp.%d.%d" % (health_path, os.getpid(), time.monotonic_ns())
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    try:
        fd = os.open(tmp_path, flags, 0o600)
        os.fchmod(fd, 0o600)
        raw = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
        view = memoryview(raw)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write writing supervisor health")
            written += n
        try:
            os.fsync(fd)
        except OSError:
            pass
        os.close(fd)
        fd = -1
        if os.path.islink(health_path):
            os.unlink(tmp_path)
            return False
        os.replace(tmp_path, health_path)
        return True
    except OSError:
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
        return False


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
    thermal_state=None,
    thermal_sys_root=None,
    thermal_high_c=None,
    thermal_recovery_c=None,
    thermal_deadman_seconds=None,
    thermal_lock_path=None,
    thermal_out_dir=None,
    thermal_snapshot_path=None,
    thermal_snapshot_fn=None,
    health_path=None,
):
    """Execute one supervision cycle using a single /proc snapshot and in-process trust checks."""
    global last_sntp

    base_deck = DECK if deck_dir is None else deck_dir
    target_log = LOG if log_path is None else log_path
    uid = EXPECTED_UID if expected_uid is None else expected_uid
    state = _REFUSAL_STATE if refusal_state is None else refusal_state
    bstate = _BATTERY_SHED_STATE if shed_state is None else shed_state
    tstate = _THERMAL_STATE if thermal_state is None else thermal_state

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

    # 0b. Thermal watchdog check (non-blocking delegation to power_profile/profiles.py)
    _evaluate_thermal_throttling(
        base_deck=base_deck,
        snapshot=snapshot,
        refusal_state=state,
        thermal_state=tstate,
        log_line=log_line,
        log_path=target_log,
        kmsg_path=kmsg_path,
        expected_uid=uid,
        sys_root=thermal_sys_root,
        proc_root=proc_root,
        high_watermark_c=thermal_high_c,
        recovery_watermark_c=thermal_recovery_c,
        deadman_seconds=thermal_deadman_seconds,
        profile_lock_path=thermal_lock_path,
        profile_out_dir=thermal_out_dir,
        profile_snapshot_path=thermal_snapshot_path,
        snapshot_fn=thermal_snapshot_fn,
        now=now,
    )

    # 1. Core Python daemons
    for path in daemon_list:
        if bstate.get("shed_daemons") and os.path.normpath(path) in shed_daemon_paths:
            continue
        if is_python_daemon_alive(path, snapshot):
            _clear_refusal(path, state)
            continue
        ok, err = verify_trusted_script(path, expected_uid=uid)
        if not ok:
            _record_refusal(path, path, err, state, log_line)
            continue
        try:
            p = _spawn_daemon([PYTHON_BIN, "-u", path], target_log, kmsg_path, uid)
        except OSError as exc:
            _record_refusal(path, path, "spawn failed: %s" % exc, state, log_line)
            continue
        _clear_refusal(path, state)
        log_line("[SUP] relaunched %s pid=%d" % (path, p.pid))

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
        elif is_python_daemon_alive(sensor_script, snapshot):
            _clear_refusal("sensor_daemon", state)
        else:
            ok, err = verify_trusted_script(sensor_script, expected_uid=uid)
            if ok:
                try:
                    p = _spawn_daemon([PYTHON_BIN, "-u", sensor_script], target_log, kmsg_path, uid)
                except OSError as exc:
                    _record_refusal("sensor_daemon", sensor_script, "spawn failed: %s" % exc, state, log_line)
                else:
                    _clear_refusal("sensor_daemon", state)
                    log_line("[SUP] relaunched %s pid=%d" % (sensor_script, p.pid))
            else:
                _record_refusal("sensor_daemon", sensor_script, err, state, log_line)
    else:
        _record_refusal("sensor_daemon", sensor_script, sensor_skip_reason, state, log_line)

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
        elif is_python_daemon_alive(lab_script, snapshot):
            _clear_refusal("wifi_motion_lab", state)
        else:
            ok, err = check_wifi_motion_lab_target(lab_script, expected_uid=uid)
            if ok:
                lab_cmd = [PYTHON_BIN, "-u", lab_script]
                if os.environ.get("DECK_WIFI_MOTION_LAB_LOG_SAMPLES", "0") != "1":
                    lab_cmd.append("--transitions-only")
                try:
                    p = _spawn_daemon(lab_cmd, target_log, kmsg_path, uid)
                except OSError as exc:
                    _record_refusal("wifi_motion_lab", lab_script, "spawn failed: %s" % exc, state, log_line)
                else:
                    _clear_refusal("wifi_motion_lab", state)
                    log_line("[SUP] relaunched %s pid=%d" % (lab_script, p.pid))
            else:
                _record_refusal("wifi_motion_lab", lab_script, err, state, log_line)
    else:
        _clear_refusal("wifi_motion_lab", state)

    # 3. Optional BLE presence daemon (ble_poll.sh)
    ble_script = os.path.join(base_deck, "ble_poll.sh")
    if is_shell_daemon_alive(ble_script, snapshot):
        _clear_refusal("ble_poll", state)
    else:
        ok, err = check_ble_poll_target(ble_script, legacy_ble=legacy_ble, expected_uid=uid)
        if ok:
            try:
                p = _spawn_daemon([SH_BIN, ble_script], target_log, kmsg_path, uid)
            except OSError as exc:
                _record_refusal("ble_poll", ble_script, "spawn failed: %s" % exc, state, log_line)
            else:
                _clear_refusal("ble_poll", state)
                log_line("[SUP] relaunched ble_poll pid=%d" % p.pid)
        else:
            _record_refusal("ble_poll", ble_script, err, state, log_line)

    # 4. Android kiosk app (com.local.deckkiosk)
    suppress_kiosk = bstate.get("shed_ui") or (
        battery_cap is not None and battery_cap < BATTERY_SHED_UI_PCT
    )
    if suppress_kiosk:
        _clear_refusal("kiosk", state)
    elif is_kiosk_alive(KIOSK_PKG, snapshot):
        _clear_refusal("kiosk", state)
    else:
        ok, _rc, err_text = _run_android_cmd([AM_BIN, "start", "-n", KIOSK_ACTIVITY])
        if not ok:
            _record_refusal(
                "kiosk",
                AM_BIN,
                "kiosk launch failed: %s" % err_text,
                state,
                log_line,
            )
        else:
            _clear_refusal("kiosk", state)
            if kiosk_wait and kiosk_wait > 0:
                time.sleep(kiosk_wait)
            kiosk_pid = find_kiosk_pid(KIOSK_PKG, snapshot_proc(proc_root)) or ""
            log_line("[SUP] kiosk check relaunch pid=%s" % kiosk_pid)

    # 5. Periodic clock discipline and daily export
    if run_periodic:
        ts = time.time() if now is None else now
        if ts - last_sntp > 1800:
            last_sntp = ts
            sntp(log_fn=log_line)
        maybe_daily_export(ts)

    # 6. Supervisor health telemetry (battery + thermal throttle state)
    health = get_supervisor_health(
        shed_state=bstate,
        thermal_state=tstate,
        battery_cap=battery_cap,
        now=now,
    )
    target_health_path = health_path
    if target_health_path is None:
        if log_path is not None:
            target_health_path = os.path.join(
                os.path.dirname(target_log), "supervisor_health.json"
            )
        else:
            target_health_path = SUPERVISOR_HEALTH_PATH
    _write_supervisor_health(target_health_path, health, expected_uid=uid)
    return health


def main():
    while True:
        run_cycle()
        time.sleep(20)


if __name__ == "__main__":
    main()
