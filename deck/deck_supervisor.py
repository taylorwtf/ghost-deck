#!/usr/bin/env python3
# deck_supervisor.py — sole chroot daemon supervisor; relaunch any dead deck
# daemon within ~20s using a single /proc snapshot and in-process os.lstat
# trust checks (zero steady-state shell forks).
# Verifies REAL interpreter processes via /proc/*/cmdline so boot sh -c
# wrappers can never mask a dead daemon (v1 sh bug, live-verified 2026-11-28).
import http.client, json, math, os, shutil, signal, socket, stat, struct, subprocess, sys, tempfile, threading, time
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
HEALTH_FILE = os.environ.get(
    "DECK_SUPERVISOR_HEALTH_FILE", os.path.join(LOG_DIR, "supervisor-health.json")
)


def _parse_positive_float(raw, default):
    if raw is None:
        return default
    try:
        val = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if math.isfinite(val) and val > 0:
        return val
    return default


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


BACKOFF_BASE = _parse_positive_float(os.environ.get("DECK_SUP_BACKOFF_BASE"), 20.0)
BACKOFF_MAX = _parse_positive_float(os.environ.get("DECK_SUP_BACKOFF_MAX"), 300.0)
if BACKOFF_BASE > BACKOFF_MAX:
    BACKOFF_BASE = BACKOFF_MAX
DEGRADED_THRESHOLD = _parse_positive_int(os.environ.get("DECK_SUP_DEGRADED_THRESHOLD"), 3)
HUNG_THRESHOLD = _parse_positive_int(os.environ.get("DECK_SUP_HUNG_THRESHOLD"), 6)

DECK_SERVER_HOST = "127.0.0.1"
DECK_SERVER_PORT = _parse_positive_int(os.environ.get("DECK_PORT"), 8400)
SERVER_PROBE_TIMEOUT = _parse_positive_float(os.environ.get("DECK_SERVER_PROBE_TIMEOUT"), 2.0)
SERVER_PROBE_FAIL_THRESHOLD = _parse_positive_int(
    os.environ.get("DECK_SERVER_PROBE_FAIL_THRESHOLD"), 3
)
KIOSK_ERR_MAX_BYTES = 512

STATUS_HEALTHY = "HEALTHY"
STATUS_RETRYING = "RETRYING"
STATUS_DEGRADED = "DEGRADED"
STATUS_HUNG = "HUNG"
_STATUS_SEVERITY = {
    STATUS_HEALTHY: 0,
    STATUS_RETRYING: 1,
    STATUS_DEGRADED: 2,
    STATUS_HUNG: 3,
}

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


def _parse_sntp_timeout(raw, default=SNTP_DEFAULT_TIMEOUT):
    if raw is None:
        return default
    try:
        timeout = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if math.isfinite(timeout) and timeout > 0:
        return timeout
    return default


SNTP_HOST = os.environ.get("DECK_SNTP_HOST", SNTP_DEFAULT_HOST).strip()
SNTP_PORT = _parse_sntp_port(os.environ.get("DECK_SNTP_PORT"), default=SNTP_DEFAULT_PORT)
SNTP_TIMEOUT = _parse_sntp_timeout(
    os.environ.get("DECK_SNTP_TIMEOUT"), default=SNTP_DEFAULT_TIMEOUT
)

PYTHON_BIN = "/usr/bin/python3"
SH_BIN = "/system/bin/sh"
AM_BIN = "/system/bin/am"
INPUT_BIN = "/system/bin/input"
KIOSK_PKG = "com.local.deckkiosk"
KIOSK_ACTIVITY = "com.local.deckkiosk/.MainActivity"
LEGACY_BLE_POLL = "/data/local/ble_poll.sh"

BATTERY_CAPACITY_PATH = os.environ.get(
    "DECK_BATTERY_CAPACITY_PATH", "/sys/class/power_supply/battery/capacity"
)
BATTERY_SHED_UI_PCT = 15
BATTERY_SHED_DAEMONS_PCT = 8
BATTERY_RESTORE_PCT = 22

CORE_DAEMON_REL = (
    "deck_server.py",
    "rf_collector.py",
    "lte/lte_watch.py",
    "lte_decode.py",
    "rf_watchdog.py",
    "usb_pull.py",
    "modem_log.py",
    "gnss_log.py",
    "talk_ptt.py",
)

SHED_DAEMON_REL = (
    "lte_decode.py",
    "modem_log.py",
    "gnss_log.py",
    "talk_ptt.py",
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


def check_wifi_motion_lab_target(lab_script, expected_uid=0):
    """Validate optional deck/lab/wifi_motion_lab.py target behind full trust checks."""
    if not lab_script:
        return False, "empty lab script path"
    lab_dir = os.path.dirname(lab_script)
    deck_dir = os.path.dirname(lab_dir)
    ok, err = verify_trusted_dir(deck_dir, expected_uid=expected_uid)
    if not ok:
        return False, "deck %s" % err
    return verify_trusted_script(lab_script, expected_uid=expected_uid)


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


def _rotate_lock_is_stale(lock_dir, stale_secs, now=None):
    """Return True if lock_dir is older than stale_secs based on owner ts or mtime."""
    cur = time.time() if now is None else float(now)
    owner_path = os.path.join(lock_dir, "owner")
    try:
        if not os.path.islink(owner_path) and os.path.isfile(owner_path):
            with open(owner_path, "r", encoding="utf-8") as fh:
                parts = fh.read().strip().split()
            if len(parts) >= 2:
                owner_ts = int(parts[1])
                if (cur - owner_ts) >= stale_secs:
                    return True
    except (OSError, ValueError):
        pass
    try:
        st = os.lstat(lock_dir)
        if (cur - st.st_mtime) >= stale_secs:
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
            try:
                fd = os.open(
                    owner_path,
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                )
                try:
                    os.write(fd, ("%d %d\n" % (os.getpid(), int(time.time()))).encode("ascii"))
                finally:
                    os.close(fd)
            except OSError:
                pass
            return lock_dir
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


def _release_rotate_lock(lock_dir):
    if not lock_dir or os.path.islink(lock_dir):
        return
    owner_path = os.path.join(lock_dir, "owner")
    try:
        if not os.path.islink(owner_path) and os.path.lexists(owner_path):
            os.unlink(owner_path)
    except OSError:
        pass
    try:
        os.rmdir(lock_dir)
    except OSError:
        shutil.rmtree(lock_dir, ignore_errors=True)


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

    lock_dir = _acquire_rotate_lock(
        path,
        stale_secs=lock_stale_secs,
        wait_secs=lock_wait_secs,
    )
    if lock_dir is None:
        return False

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
            oldest = "%s.%d" % (path, backups)
            if os.path.lexists(oldest):
                os.unlink(oldest)
            for i in range(backups - 1, 0, -1):
                src = "%s.%d" % (path, i)
                dst = "%s.%d" % (path, i + 1)
                if os.path.isfile(src) and not os.path.islink(src):
                    if os.path.lexists(dst):
                        os.unlink(dst)
                    os.replace(src, dst)
            first = "%s.1" % path
            if os.path.lexists(first):
                os.unlink(first)
            shutil.copyfile(path, first)
            try:
                os.chmod(first, 0o600)
            except OSError:
                pass

        os.truncate(path, 0)
        return True
    finally:
        _release_rotate_lock(lock_dir)


def kmsg_fallback(msg, kmsg_path=None):
    """Best-effort fallback to /dev/kmsg (tagged [ghost-deck]), then stderr."""
    target = KMSG if kmsg_path is None else kmsg_path
    text = msg.rstrip("\n")
    if target:
        try:
            with open(target, "a", encoding="utf-8") as kf:
                kf.write("[ghost-deck] %s\n" % text)
                kf.flush()
            return True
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
    write_log("[SUP] %s" % msg)


def sntp():
    """Best-effort clock discipline: correct system time if >2s off."""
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
            _log("NTP sync error: truncated packet (%d bytes)" % len(d))
            return False
        t = struct.unpack("!I", d[40:44])[0] - _NTP_EPOCH_OFFSET
        if t <= 0:
            _log("NTP sync error: invalid transmit timestamp (%d)" % t)
            return False
        if abs(t - time.time()) > 2:
            rc = subprocess.call(["/bin/date", "-u", "-s", "@%d" % int(t)])
            if rc == 0:
                _log("NTP step to %d" % int(t))
            else:
                _log("NTP step failed: /bin/date exited %d" % rc)
                return False
        return True
    except Exception as exc:
        _log("NTP sync error: %s" % exc)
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
            if data.get("errors"):
                _log("daily_export partial errors: %s" % json.dumps(data.get("errors"))[:200])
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
_PERIODIC_LOCK = threading.Lock()
_PERIODIC_WORKERS = {}
_BATTERY_SHED_STATE = {"shed_ui": False, "shed_daemons": False}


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


class TargetHealth(object):
    """Per-target failure counter, exponential backoff schedule, and health state."""

    def __init__(self, name):
        self.name = name
        self.status = STATUS_HEALTHY
        self.failures = 0
        self.next_retry_at = 0.0
        self.last_error = ""
        self.probe_failures = 0

    def to_dict(self):
        return {
            "status": self.status,
            "failures": self.failures,
            "next_retry_at": self.next_retry_at,
            "last_error": self.last_error,
            "probe_failures": self.probe_failures,
        }


class SupervisorState(object):
    """Mutable supervision state: per-target backoff/health and tracked child Popen handles."""

    def __init__(
        self,
        backoff_base=None,
        backoff_max=None,
        degraded_threshold=None,
        hung_threshold=None,
        probe_fail_threshold=None,
    ):
        base = BACKOFF_BASE if backoff_base is None else float(backoff_base)
        cap = BACKOFF_MAX if backoff_max is None else float(backoff_max)
        if base <= 0:
            base = 20.0
        if cap <= 0:
            cap = 300.0
        if base > cap:
            base = cap
        self.backoff_base = base
        self.backoff_max = cap
        self.degraded_threshold = (
            DEGRADED_THRESHOLD if degraded_threshold is None else max(1, int(degraded_threshold))
        )
        self.hung_threshold = (
            HUNG_THRESHOLD if hung_threshold is None else max(1, int(hung_threshold))
        )
        self.probe_fail_threshold = (
            SERVER_PROBE_FAIL_THRESHOLD
            if probe_fail_threshold is None
            else max(1, int(probe_fail_threshold))
        )
        self.targets = {}
        self.tracked_procs = {}

    def get_target(self, key):
        target = self.targets.get(key)
        if target is None:
            target = TargetHealth(key)
            self.targets[key] = target
        return target

    def can_retry(self, key, now):
        target = self.get_target(key)
        return float(now) >= target.next_retry_at

    def compute_backoff(self, failures):
        if failures <= 0:
            return 0.0
        exponent = min(failures - 1, 30)
        delay = self.backoff_base * (2 ** exponent)
        return min(delay, self.backoff_max)

    def _status_for_failures(self, failures):
        if failures <= 0:
            return STATUS_HEALTHY
        if failures >= self.hung_threshold:
            return STATUS_HUNG
        if failures >= self.degraded_threshold:
            return STATUS_DEGRADED
        return STATUS_RETRYING

    def record_failure(self, key, now, reason="", log_fn=None):
        target = self.get_target(key)
        prev_status = target.status
        target.failures += 1
        delay = self.compute_backoff(target.failures)
        target.next_retry_at = float(now) + delay
        target.status = self._status_for_failures(target.failures)
        clean_reason = " ".join(str(reason or "").splitlines()).strip()
        target.last_error = clean_reason
        if log_fn is not None and target.status != prev_status:
            log_fn(
                "[SUP] health %s %s->%s failures=%d backoff=%.0fs reason=%s"
                % (
                    key,
                    prev_status,
                    target.status,
                    target.failures,
                    delay,
                    clean_reason or "none",
                )
            )
        return target

    def record_healthy(self, key, now=None, log_fn=None):
        target = self.get_target(key)
        prev_status = target.status
        target.failures = 0
        target.next_retry_at = 0.0
        target.last_error = ""
        target.probe_failures = 0
        target.status = STATUS_HEALTHY
        if log_fn is not None and prev_status != STATUS_HEALTHY:
            log_fn("[SUP] health %s %s->HEALTHY failures=0" % (key, prev_status))
        return target

    def track_process(self, proc):
        if proc is not None and getattr(proc, "pid", None) is not None:
            self.tracked_procs[proc.pid] = proc

    def overall_status(self):
        worst = STATUS_HEALTHY
        for target in self.targets.values():
            if _STATUS_SEVERITY.get(target.status, 0) > _STATUS_SEVERITY.get(worst, 0):
                worst = target.status
        return worst

    def snapshot(self, now):
        ts = float(now)
        updated_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
        return {
            "status": self.overall_status(),
            "updated_at": ts,
            "updated_utc": updated_utc,
            "targets": {k: v.to_dict() for k, v in sorted(self.targets.items())},
        }


_SUPERVISOR_STATE = SupervisorState()


def write_supervisor_health(health_path, state_snapshot, expected_uid=0, kmsg_path=None):
    """Atomically persist structured supervisor health state after trust checks."""
    if not health_path:
        kmsg_fallback("[SUP] REFUSED supervisor_health: empty path", kmsg_path=kmsg_path)
        return False

    parent = os.path.dirname(health_path)
    if parent:
        if os.path.islink(parent):
            kmsg_fallback(
                "[SUP] REFUSED supervisor_health (%s): parent directory is a symlink" % health_path,
                kmsg_path=kmsg_path,
            )
            return False
        if not os.path.exists(parent):
            grandparent = os.path.dirname(parent)
            if grandparent and expected_uid is not None:
                ok_gp, err_gp = verify_trusted_dir(grandparent, expected_uid=expected_uid)
                if not ok_gp:
                    kmsg_fallback(
                        "[SUP] REFUSED supervisor_health (%s): %s" % (health_path, err_gp),
                        kmsg_path=kmsg_path,
                    )
                    return False
            try:
                os.makedirs(parent, mode=0o700, exist_ok=True)
                os.chmod(parent, 0o700)
            except OSError as exc:
                kmsg_fallback(
                    "[SUP] ERROR creating supervisor_health dir %s: %s" % (parent, exc),
                    kmsg_path=kmsg_path,
                )
                return False

    ok_dir, err_dir = verify_trusted_dir(parent, expected_uid=expected_uid)
    if not ok_dir:
        kmsg_fallback(
            "[SUP] REFUSED supervisor_health (%s): %s" % (health_path, err_dir),
            kmsg_path=kmsg_path,
        )
        return False

    ok_file, err_file = verify_trusted_log(health_path, expected_uid=expected_uid)
    if not ok_file:
        kmsg_fallback(
            "[SUP] REFUSED supervisor_health (%s): %s" % (health_path, err_file),
            kmsg_path=kmsg_path,
        )
        return False

    tmp_path = "%s.tmp.%d" % (health_path, os.getpid())
    ok_tmp, err_tmp = verify_trusted_log(tmp_path, expected_uid=expected_uid)
    if not ok_tmp:
        kmsg_fallback(
            "[SUP] REFUSED supervisor_health temp (%s): %s" % (tmp_path, err_tmp),
            kmsg_path=kmsg_path,
        )
        return False

    payload = (json.dumps(state_snapshot, sort_keys=True, indent=2) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(tmp_path, flags, 0o600)
        try:
            os.write(fd, payload)
            try:
                os.fsync(fd)
            except OSError:
                pass
        finally:
            os.close(fd)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, health_path)
        return True
    except OSError as exc:
        try:
            if os.path.lexists(tmp_path) and not os.path.islink(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        kmsg_fallback(
            "[SUP] ERROR writing supervisor_health (%s): %s" % (health_path, exc),
            kmsg_path=kmsg_path,
        )
        return False


def reap_children(tracked_procs=None):
    """Reap exited child processes via tracked Popen.poll() and non-blocking waitpid."""
    reaped = []
    if tracked_procs is not None:
        for pid in list(tracked_procs.keys()):
            proc = tracked_procs.get(pid)
            if proc is None:
                tracked_procs.pop(pid, None)
                continue
            try:
                rc = proc.poll()
            except Exception:
                tracked_procs.pop(pid, None)
                continue
            if rc is not None:
                tracked_procs.pop(pid, None)
                reaped.append((pid, rc))

    while True:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            break
        except OSError:
            break
        if pid <= 0:
            break
        reaped.append((pid, status))
    return reaped


def start_background_job(name, fn, on_done=None, workers=None, lock=None):
    """Start at most one daemon worker thread per named periodic job."""
    worker_map = _PERIODIC_WORKERS if workers is None else workers
    worker_lock = _PERIODIC_LOCK if lock is None else lock
    with worker_lock:
        existing = worker_map.get(name)
        if existing is not None and existing.is_alive():
            return False

        def _runner():
            result = None
            try:
                result = fn()
            except Exception as exc:
                _log("background job %s error: %s" % (name, exc))
            if on_done is not None:
                try:
                    on_done(result)
                except Exception as exc:
                    _log("background job %s callback error: %s" % (name, exc))

        t = threading.Thread(target=_runner, name="sup-%s" % name, daemon=True)
        worker_map[name] = t
        t.start()
        return True


def probe_deck_server(
    host=DECK_SERVER_HOST,
    port=None,
    path="/",
    timeout=None,
):
    """Short-timeout loopback HTTP liveness probe for deck_server.py."""
    target_port = DECK_SERVER_PORT if port is None else int(port)
    target_timeout = SERVER_PROBE_TIMEOUT if timeout is None else float(timeout)
    conn = None
    try:
        conn = http.client.HTTPConnection(host, target_port, timeout=target_timeout)
        conn.request("GET", path, headers={"Host": "%s:%d" % (host, target_port)})
        resp = conn.getresponse()
        resp.read(256)
        if 200 <= resp.status < 500:
            return True, ""
        return False, "HTTP %d" % resp.status
    except Exception as exc:
        return False, str(exc)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _terminate_pids(pids, grace_secs=1.0, kill_fn=None):
    """Send SIGTERM to wedged daemon PIDs, wait briefly, then SIGKILL survivors."""
    killer = os.kill if kill_fn is None else kill_fn
    live = []
    for raw_pid in pids:
        try:
            pid = int(raw_pid)
        except (TypeError, ValueError):
            continue
        if pid <= 0:
            continue
        try:
            killer(pid, signal.SIGTERM)
            live.append(pid)
        except ProcessLookupError:
            pass
        except OSError:
            pass

    if not live or grace_secs <= 0 or kill_fn is not None:
        return live

    deadline = time.monotonic() + float(grace_secs)
    while live and time.monotonic() < deadline:
        still_alive = []
        for pid in live:
            try:
                os.kill(pid, 0)
                still_alive.append(pid)
            except ProcessLookupError:
                pass
            except OSError:
                pass
        live = still_alive
        if live:
            time.sleep(0.05)

    for pid in live:
        try:
            killer(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            pass
    return live


def _build_am_env(base_env=None):
    """Prepend /system/bin to PATH for Android /system/bin/am invocations."""
    env = dict(os.environ if base_env is None else base_env)
    cur_path = env.get("PATH", "")
    parts = [p for p in cur_path.split(":") if p]
    if not parts or parts[0] != "/system/bin":
        env["PATH"] = "/system/bin:" + cur_path if cur_path else "/system/bin"
    return env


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


def _spawn_daemon(cmd, log_path, kmsg_path, expected_uid):
    lf = open_daemon_log(log_path=log_path, kmsg_path=kmsg_path, expected_uid=expected_uid)
    try:
        out = lf if lf is not None else subprocess.DEVNULL
        return subprocess.Popen(
            cmd,
            stdout=out,
            stderr=out,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    finally:
        if lf is not None:
            lf.close()


def maybe_daily_export(now=None, async_mode=False, workers=None):
    global last_export_day, last_export_attempt
    if now is None:
        now = time.time()
    lt = time.localtime(now)
    day = time.strftime("%Y%m%d", lt)
    if time.strftime("%H%M", lt) >= "0010":
        return False

    with _PERIODIC_LOCK:
        if last_export_day == day:
            return False
        if last_export_attempt is not None and (now - last_export_attempt) < EXPORT_RETRY_COOLDOWN:
            return False

    if async_mode:
        def _on_done(ok):
            global last_export_day
            if ok:
                with _PERIODIC_LOCK:
                    last_export_day = day

        started = start_background_job(
            "daily_export",
            daily_export,
            on_done=_on_done,
            workers=workers,
        )
        if started:
            with _PERIODIC_LOCK:
                last_export_attempt = now
        return started

    with _PERIODIC_LOCK:
        last_export_attempt = now
    if daily_export():
        with _PERIODIC_LOCK:
            last_export_day = day
        return True
    return False


def _normalize_probe_result(res):
    if isinstance(res, tuple) and len(res) >= 2:
        return bool(res[0]), str(res[1] or "")
    return bool(res), "" if res else "probe failed"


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
        return

    _clear_refusal("battery_capacity", refusal_state)

    if cap < BATTERY_SHED_UI_PCT and not shed_state["shed_ui"]:
        shed_state["shed_ui"] = True
        log_line("[SUP] battery cap=%d%% shed_ui: sleep screen + force-stop %s" % (cap, KIOSK_PKG))
        for cmd in (
            [INPUT_BIN, "keyevent", "26"],
            [AM_BIN, "force-stop", KIOSK_PKG],
        ):
            try:
                subprocess.call(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                )
            except OSError as exc:
                log_line("[SUP] battery shed_ui command failed (%s): %s" % (" ".join(cmd), exc))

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
    supervisor_state=None,
    health_path=None,
    server_probe=None,
    kill_fn=None,
    periodic_workers=None,
    battery_capacity_path=None,
    shed_state=None,
):
    """Execute one supervision cycle using a single /proc snapshot and in-process trust checks."""
    global last_sntp

    base_deck = DECK if deck_dir is None else deck_dir
    target_log = LOG if log_path is None else log_path
    uid = EXPECTED_UID if expected_uid is None else expected_uid
    state = _REFUSAL_STATE if refusal_state is None else refusal_state
    if supervisor_state is None:
        sup_state = (
            _SUPERVISOR_STATE
            if (deck_dir is None and refusal_state is None)
            else SupervisorState()
        )
    else:
        sup_state = supervisor_state
    ts = time.time() if now is None else float(now)

    if health_path is None:
        target_health = (
            HEALTH_FILE
            if log_path is None
            else os.path.join(os.path.dirname(target_log), "supervisor-health.json")
        )
    else:
        target_health = health_path
    bstate = _BATTERY_SHED_STATE if shed_state is None else shed_state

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

    # Reap any exited children from previous cycles before inspecting /proc
    reap_children(sup_state.tracked_procs)

    snapshot = snapshot_proc(proc_root)

    # 0. Tiered battery load shedding (in-memory hysteresis; no on-disk flags)
    _evaluate_battery_shedding(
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

    # Determine active loopback probe for deck_server.py
    active_server_probe = server_probe
    if active_server_probe is None and proc_root == "/proc":
        active_server_probe = probe_deck_server

    # 1. Core Python daemons
    for path in daemon_list:
        if bstate.get("shed_daemons") and os.path.normpath(path) in shed_daemon_paths:
            continue
        target_key = os.path.relpath(path, base_deck) if path.startswith(base_deck + os.sep) else os.path.basename(path)
        pids = find_python_daemon_pids(path, snapshot)
        is_server = os.path.basename(path) == "deck_server.py"

        if pids:
            if is_server and active_server_probe is not None:
                ok_probe, probe_err = _normalize_probe_result(active_server_probe())
                if ok_probe:
                    _clear_refusal(path, state)
                    sup_state.record_healthy(target_key, ts, log_line)
                    continue
                t_health = sup_state.get_target(target_key)
                t_health.probe_failures += 1
                log_line(
                    "[SUP] deck_server.py liveness probe failed (%d/%d): %s"
                    % (t_health.probe_failures, sup_state.probe_fail_threshold, probe_err)
                )
                if t_health.probe_failures < sup_state.probe_fail_threshold:
                    continue
                # Consecutive probe failures reached threshold: terminate wedged process
                log_line(
                    "[SUP] deck_server.py wedged after %d failed probes; terminating pid(s)=%s"
                    % (t_health.probe_failures, ",".join(str(pid) for pid in pids))
                )
                _terminate_pids(pids, kill_fn=kill_fn)
                reap_children(sup_state.tracked_procs)
                t_health.probe_failures = 0
                if not sup_state.can_retry(target_key, ts):
                    continue
                ok, err = verify_trusted_script(path, expected_uid=uid)
                if not ok:
                    _record_refusal(path, path, err, state, log_line)
                    sup_state.record_failure(target_key, ts, "refused: %s" % err, log_line)
                    continue
                try:
                    p = _spawn_daemon([PYTHON_BIN, "-u", path], target_log, kmsg_path, uid)
                except OSError as exc:
                    _record_refusal(path, path, "spawn failed: %s" % exc, state, log_line)
                    sup_state.record_failure(target_key, ts, "spawn failed: %s" % exc, log_line)
                    continue
                sup_state.track_process(p)
                _clear_refusal(path, state)
                sup_state.record_failure(
                    target_key, ts, "restarted wedged deck_server.py (%s)" % probe_err, log_line
                )
                log_line("[SUP] relaunched %s pid=%d" % (path, p.pid))
                continue
            _clear_refusal(path, state)
            sup_state.record_healthy(target_key, ts, log_line)
            continue

        if not sup_state.can_retry(target_key, ts):
            continue
        ok, err = verify_trusted_script(path, expected_uid=uid)
        if not ok:
            _record_refusal(path, path, err, state, log_line)
            sup_state.record_failure(target_key, ts, "refused: %s" % err, log_line)
            continue
        try:
            p = _spawn_daemon([PYTHON_BIN, "-u", path], target_log, kmsg_path, uid)
        except OSError as exc:
            _record_refusal(path, path, "spawn failed: %s" % exc, state, log_line)
            sup_state.record_failure(target_key, ts, "spawn failed: %s" % exc, log_line)
            continue
        sup_state.track_process(p)
        _clear_refusal(path, state)
        sup_state.record_failure(target_key, ts, "relaunched pid=%d" % p.pid, log_line)
        log_line("[SUP] relaunched %s pid=%d" % (path, p.pid))

    # 2. Optional lab daemon: enabled only when explicitly opted in via env or trusted flag file
    if enable_wifi_motion_lab is None:
        env_opt_in = os.environ.get("DECK_ENABLE_WIFI_MOTION_LAB", "0") == "1"
    else:
        env_opt_in = bool(enable_wifi_motion_lab)
    lab_flag = os.path.join(base_deck, "lab", ".enable_wifi_motion_lab")
    lab_opted_in = env_opt_in or verify_trusted_script(lab_flag, expected_uid=uid)[0]
    if lab_opted_in:
        lab_script = os.path.join(base_deck, "lab", "wifi_motion_lab.py")
        if is_python_daemon_alive(lab_script, snapshot):
            _clear_refusal("wifi_motion_lab", state)
            sup_state.record_healthy("wifi_motion_lab", ts, log_line)
        elif sup_state.can_retry("wifi_motion_lab", ts):
            ok, err = check_wifi_motion_lab_target(lab_script, expected_uid=uid)
            if ok:
                try:
                    p = _spawn_daemon([PYTHON_BIN, "-u", lab_script], target_log, kmsg_path, uid)
                except OSError as exc:
                    _record_refusal("wifi_motion_lab", lab_script, "spawn failed: %s" % exc, state, log_line)
                    sup_state.record_failure("wifi_motion_lab", ts, "spawn failed: %s" % exc, log_line)
                else:
                    sup_state.track_process(p)
                    _clear_refusal("wifi_motion_lab", state)
                    sup_state.record_failure("wifi_motion_lab", ts, "relaunched pid=%d" % p.pid, log_line)
                    log_line("[SUP] relaunched %s pid=%d" % (lab_script, p.pid))
            else:
                _record_refusal("wifi_motion_lab", lab_script, err, state, log_line)
                sup_state.record_failure("wifi_motion_lab", ts, "refused: %s" % err, log_line)
    else:
        _clear_refusal("wifi_motion_lab", state)

    # 3. Optional BLE presence daemon (ble_poll.sh)
    ble_script = os.path.join(base_deck, "ble_poll.sh")
    if is_shell_daemon_alive(ble_script, snapshot):
        _clear_refusal("ble_poll", state)
        sup_state.record_healthy("ble_poll", ts, log_line)
    else:
        ok, err = check_ble_poll_target(ble_script, legacy_ble=legacy_ble, expected_uid=uid)
        if ok:
            if sup_state.can_retry("ble_poll", ts):
                try:
                    p = _spawn_daemon([SH_BIN, ble_script], target_log, kmsg_path, uid)
                except OSError as exc:
                    _record_refusal("ble_poll", ble_script, "spawn failed: %s" % exc, state, log_line)
                    sup_state.record_failure("ble_poll", ts, "spawn failed: %s" % exc, log_line)
                else:
                    sup_state.track_process(p)
                    _clear_refusal("ble_poll", state)
                    sup_state.record_failure("ble_poll", ts, "relaunched pid=%d" % p.pid, log_line)
                    log_line("[SUP] relaunched ble_poll pid=%d" % p.pid)
        else:
            _record_refusal("ble_poll", ble_script, err, state, log_line)

    # 4. Android kiosk app (com.local.deckkiosk)
    if bstate.get("shed_ui"):
        _clear_refusal("kiosk", state)
    elif is_kiosk_alive(KIOSK_PKG, snapshot):
        _clear_refusal("kiosk", state)
        sup_state.record_healthy("kiosk", ts, log_line)
    elif sup_state.can_retry("kiosk", ts):
        am_env = _build_am_env()
        err_text = ""
        try:
            with tempfile.TemporaryFile() as err_fh:
                rc = subprocess.call(
                    [AM_BIN, "start", "-n", KIOSK_ACTIVITY],
                    stdout=subprocess.DEVNULL,
                    stderr=err_fh,
                    stdin=subprocess.DEVNULL,
                    env=am_env,
                )
                err_fh.seek(0)
                err_text = (
                    err_fh.read(KIOSK_ERR_MAX_BYTES)
                    .decode("utf-8", "replace")
                    .replace("\r", " ")
                    .replace("\n", " ")
                    .strip()
                )
        except OSError as exc:
            reason = "kiosk launch failed: %s" % exc
            _record_refusal("kiosk", AM_BIN, reason, state, log_line)
            sup_state.record_failure("kiosk", ts, reason, log_line)
        else:
            if rc != 0:
                reason = "am exited %d%s" % (rc, (": " + err_text) if err_text else "")
                log_line(
                    "[SUP] kiosk relaunch failed rc=%d%s"
                    % (rc, (" err=" + err_text) if err_text else "")
                )
                sup_state.record_failure("kiosk", ts, reason, log_line)
            else:
                _clear_refusal("kiosk", state)
                if kiosk_wait and kiosk_wait > 0:
                    time.sleep(kiosk_wait)
                kiosk_pid = find_kiosk_pid(KIOSK_PKG, snapshot_proc(proc_root)) or ""
                if kiosk_pid:
                    sup_state.record_healthy("kiosk", ts, log_line)
                    log_line("[SUP] kiosk check relaunch pid=%s" % kiosk_pid)
                else:
                    reason = "kiosk not running after am start (rc=0)"
                    log_line("[SUP] kiosk relaunch failed: %s" % reason)
                    sup_state.record_failure("kiosk", ts, reason, log_line)

    # 5. Persist structured supervisor health state atomically
    if target_health:
        write_supervisor_health(
            target_health,
            sup_state.snapshot(ts),
            expected_uid=uid,
            kmsg_path=kmsg_path,
        )

    # 6. Periodic clock discipline and daily export (bounded async workers)
    if run_periodic:
        if ts - last_sntp > 1800:
            if start_background_job("sntp", sntp, workers=periodic_workers):
                last_sntp = ts
        maybe_daily_export(ts, async_mode=True, workers=periodic_workers)


def main():
    while True:
        run_cycle()
        time.sleep(20)


if __name__ == "__main__":
    main()
