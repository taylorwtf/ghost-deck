#!/usr/bin/env python3
# rf_watchdog.py - STAGE2 alert engine. Reads live feeds; never invents.
# Wi-Fi rules (LIVE now): NEW_BSSID, EVIL_TWIN (same SSID, diff BSSID, same/adjacent chan or cipher downgrade),
# OPEN_CIPHER on named SSID. LTE rules (armed; active when sim=READY): UNSEEN_PCI_TAC,
# RAT_DOWNGRADE, RSRP_DROP>15dB. BLE tracker rule dormant (STANDBY_STACK_LOCKED).
import copy, json, math, os, queue, sqlite3, sys, threading, time, urllib.request
from datetime import datetime

_DECK_DIR = os.path.dirname(os.path.abspath(__file__))
if _DECK_DIR and _DECK_DIR not in sys.path:
    sys.path.insert(0, _DECK_DIR)
try:
    from rfdb_fleet import get_local_node_id, table_has_column
except ImportError:  # pragma: no cover - package import path
    from deck.rfdb_fleet import get_local_node_id, table_has_column
try:
    from state_io import RotatingJsonlWriter, atomic_write_json, fsync_dir
except ImportError:  # pragma: no cover - package import path
    from deck.state_io import RotatingJsonlWriter, atomic_write_json, fsync_dir

DB = "/root/deck/rf.db"
STATE = "/data/adb/edge-core/deck_state.json"
BASE = "/root/deck/watchdog.json"
OUT = "/data/adb/edge-core/watchdog_state.json"
ALERTS_JSONL = "/data/local/alerts.jsonl"
ALERTS_LOG_MAX_BYTES = int(os.environ.get("ALERTS_LOG_MAX_BYTES", str(5 * 1024 * 1024)))
ALERTS_LOG_BACKUPS = int(os.environ.get("ALERTS_LOG_BACKUPS", "1"))
ALERTS_LOCK_TIMEOUT = float(os.environ.get("ALERTS_LOCK_TIMEOUT", "2.0"))
WD_RESET = "/data/adb/edge-core/wd_reset"
LTE_STATE = "/data/adb/edge-core/lte_state.json"
MIB_OBS = "/data/adb/edge-core/mib_obs.json"
PAGING_OBS = "/data/adb/edge-core/paging_obs.json"
HA_URL = os.environ.get("HA_URL", "http://192.168.137.1:8123")  # operator-authoritative; old HA IPs are banned, do not reintroduce
HA_TOKEN_FILE = "/root/deck/ha_token"
HA_OK = os.environ.get("HA_OK", "/data/adb/edge-core/ha_ok")
HA_TIMEOUT = 2
HA_QUEUE_MAX = 64
HA_BACKOFF_BASE = 5.0
HA_BACKOFF_MAX = 60.0
HA_OUTBOX_MAX_ROWS = int(os.environ.get("HA_OUTBOX_MAX_ROWS", "256"))
HA_OUTBOX_MAX_AGE_S = float(os.environ.get("HA_OUTBOX_MAX_AGE_S", str(24 * 3600)))
CYCLE = 10
SQLITE_TIMEOUT = 15
SQLITE_BUSY_TIMEOUT_MS = 15000
LOOP_BACKOFF_BASE = 5.0
LOOP_BACKOFF_MAX = 60.0
EVIL_TWIN_RECENCY_S = 300
IGNORED_SSIDS = frozenset({"<hidden>", "<unknown ssid>"})
_hb = 0


def _is_named_ssid(ssid):
    if not ssid:
        return False
    norm = str(ssid).strip()
    if len(norm) >= 2 and norm[0] == '"' and norm[-1] == '"':
        norm = norm[1:-1].strip()
    return bool(norm) and norm.lower() not in IGNORED_SSIDS


def _classify_cipher(cipher):
    """Classify a live wifi.cipher string into 'strong', 'weak', or 'unknown'."""
    if cipher is None:
        return "unknown"
    raw = str(cipher).strip()
    if not raw or raw == "?":
        return "unknown"
    upper = raw.upper()

    if "[" in upper and "]" in upper:
        tokens = [
            tok.split("]", 1)[0].strip()
            for tok in upper.split("[")
            if "]" in tok
        ]
        tokens = [tok for tok in tokens if tok]
        if not tokens:
            return "unknown"
        if any(
            tok.startswith(("WPA3", "WPA2", "RSN")) or "SAE" in tok or tok == "OWE"
            for tok in tokens
        ):
            return "strong"
        if any(
            tok in ("ESS", "IBSS", "OPEN", "WEP", "WPA")
            or tok.startswith(("WEP", "WPA-"))
            for tok in tokens
        ):
            return "weak"
        return "unknown"

    if upper == "UNKNOWN":
        return "unknown"
    if (
        "WPA3" in upper
        or "WPA2" in upper
        or upper == "RSN"
        or upper.startswith("RSN-")
        or "SAE" in upper
    ):
        return "strong"
    if upper in ("OPEN", "NONE", "WEP", "WPA", "WPA-PSK", "WPA-EAP") or upper.startswith(("WEP", "WPA-")):
        return "weak"
    return "unknown"


def _valid_earfcn(val):
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val > 0 else None
    if isinstance(val, str):
        s = val.strip()
        if s.isdigit():
            iv = int(s)
            return iv if iv > 0 else None
    return None


def _finite_num(val):
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    if not math.isfinite(val):
        return None
    return float(val)


def _wifi_row_rank(row):
    _, ssid, mhz, rssi, cipher, last = row
    last_num = _finite_num(last)
    rssi_num = _finite_num(rssi)
    mhz_num = _finite_num(mhz)
    return (
        1 if last_num is not None else 0,
        last_num if last_num is not None else 0.0,
        1 if rssi_num is not None else 0,
        rssi_num if rssi_num is not None else 0.0,
        1 if mhz is not None else 0,
        1 if mhz_num is not None else 0,
        mhz_num if mhz_num is not None else 0.0,
        "" if mhz is None else str(mhz),
        1 if ssid not in (None, "") else 0,
        1 if ssid is not None else 0,
        "" if ssid is None else str(ssid),
        1 if cipher not in (None, "") else 0,
        1 if cipher is not None else 0,
        "" if cipher is None else str(cipher),
    )


def _dedupe_wifi_rows(rows):
    best = {}
    for row in rows:
        bssid = row[0]
        rank = _wifi_row_rank(row)
        prev = best.get(bssid)
        if prev is None or rank > prev[0]:
            best[bssid] = (rank, row)
    return [
        row
        for _, (_, row) in sorted(
            best.items(),
            key=lambda kv: (kv[0] is None, "" if kv[0] is None else str(kv[0])),
        )
    ]
_ha_lock = threading.Lock()
_ha_queue = None
_ha_worker = None
_ha_wake_event = None
_ha_stop_event = None
_ha_consec_fails = 0
_ha_cooldown_until = 0.0
_HA_WAKE = object()
_HA_STOP = object()

ALERT_T = {}
def fresh(rule, key, cool=900, alert_t=None):
    import hashlib
    target = ALERT_T if alert_t is None else alert_t
    k = rule + "|" + hashlib.sha1(str(key).encode()).hexdigest()[:12]
    t = time.monotonic()
    expired = [ek for ek, et in target.items() if t - et >= cool]
    for ek in expired:
        del target[ek]
    if k in target:
        return False
    target[k] = t
    return True


def _same_file_stat(st1, st2):
    return (
        st1.st_dev == st2.st_dev
        and st1.st_ino == st2.st_ino
        and st1.st_mtime_ns == st2.st_mtime_ns
        and st1.st_size == st2.st_size
    )

def now(): return datetime.now().astimezone().isoformat(timespec="milliseconds")


def format_ledger_alert(alert):
    """Normalize an RF watchdog alert for the shared JSONL ledger."""
    ts_val = alert.get("ts") or now()
    rule = alert.get("rule") or ""
    detail = alert.get("data")
    if detail is None:
        detail = alert.get("msg", alert.get("detail", ""))
    sev = alert.get("sev") or "INFO"
    level = {"HIGH": "WARN"}.get(sev, sev)
    rec = {
        "ts": ts_val,
        "level": level,
        "text": detail,
        "source": "rf_watchdog",
        "sev": sev,
        "rule": rule,
        "data": detail,
        "detail": detail,
        "ack_id": f"{ts_val}|{rule}",
    }
    if alert.get("key"):
        rec["key"] = alert["key"]
    return rec


def append_alerts_jsonl(records, path=None, max_bytes=None, backup_count=None, lock_timeout=None):
    """Append normalized alert record(s) without blocking RF monitoring."""
    if not records:
        return True
    items = [records] if isinstance(records, dict) else list(records)
    if not items:
        return True
    target = ALERTS_JSONL if path is None else path
    cap = ALERTS_LOG_MAX_BYTES if max_bytes is None else max_bytes
    backups = ALERTS_LOG_BACKUPS if backup_count is None else backup_count
    timeout = ALERTS_LOCK_TIMEOUT if lock_timeout is None else lock_timeout
    try:
        writer = RotatingJsonlWriter(
            target,
            max_bytes=cap,
            backup_count=backups,
            keep_open=False,
            file_lock=True,
            lock_timeout=timeout,
        )
        for rec in items:
            writer.write_record(rec)
        return True
    except OSError as exc:
        try:
            sys.stderr.write(f"rf_watchdog: alerts ledger write failed ({target}): {exc}\n")
        except Exception:
            pass
        return False


def _read_ha_token():
    try:
        with open(HA_TOKEN_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _touch_ha_ok():
    target = HA_OK
    if not target:
        return
    abs_target = os.path.abspath(target)
    parent = os.path.dirname(abs_target)
    base = os.path.basename(abs_target)
    tmp_path = os.path.join(
        parent,
        ".%s.%d.%d.tmp" % (base, os.getpid(), threading.get_ident()),
    )
    try:
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(f"{time.time():.6f}\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, abs_target)
    except OSError:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _extract_http_status(resp):
    status = getattr(resp, "status", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    getcode = getattr(resp, "getcode", None)
    if callable(getcode):
        code = getcode()
        if isinstance(code, int) and not isinstance(code, bool):
            return code
    return 200


def _ha_deliver(entity, state, attrs):
    global _ha_consec_fails, _ha_cooldown_until
    now_mono = time.monotonic()
    if now_mono < _ha_cooldown_until:
        return False
    base_url = (HA_URL or "").strip().rstrip("/")
    if not base_url:
        return False
    tok = _read_ha_token()
    if not tok:
        return False
    try:
        req = urllib.request.Request(
            f"{base_url}/api/states/{entity}",
            data=json.dumps({"state": str(state), "attributes": attrs}).encode(),
            headers={"Authorization": "Bearer " + tok,
                     "Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=HA_TIMEOUT) as resp:
            resp.read()
            status = _extract_http_status(resp)
        if not 200 <= status < 300:
            raise OSError("Home Assistant returned HTTP %s" % status)
        _touch_ha_ok()
        _ha_consec_fails = 0
        _ha_cooldown_until = 0.0
        return True
    except Exception:
        _ha_consec_fails += 1
        delay = min(HA_BACKOFF_MAX, HA_BACKOFF_BASE * (2 ** (_ha_consec_fails - 1)))
        _ha_cooldown_until = time.monotonic() + delay
        return False


def _ensure_ha_outbox(db):
    db.execute(
        "CREATE TABLE IF NOT EXISTS ha_outbox ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "entity TEXT NOT NULL, "
        "state TEXT NOT NULL, "
        "attrs TEXT NOT NULL, "
        "created_ts REAL NOT NULL, "
        "attempts INTEGER NOT NULL DEFAULT 0, "
        "next_attempt_ts REAL NOT NULL DEFAULT 0)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_ha_outbox_due "
        "ON ha_outbox(next_attempt_ts, id)"
    )


def init_ha_outbox(db_path=None):
    """Ensure the bounded ha_outbox table exists in rf.db."""
    db = _open_db(db_path)
    try:
        _ensure_ha_outbox(db)
        db.commit()
    finally:
        db.close()


def _prune_ha_outbox(db, now_ts):
    max_age = float(HA_OUTBOX_MAX_AGE_S)
    if max_age >= 0:
        cutoff = now_ts - max_age
        db.execute("DELETE FROM ha_outbox WHERE created_ts < ?", (cutoff,))
    max_rows = max(0, int(HA_OUTBOX_MAX_ROWS))
    if max_rows == 0:
        db.execute("DELETE FROM ha_outbox")
    else:
        db.execute(
            "DELETE FROM ha_outbox WHERE id NOT IN ("
            "SELECT id FROM ha_outbox ORDER BY id DESC LIMIT ?)",
            (max_rows,),
        )


def _enqueue_ha_outbox(db, new_alerts, ts):
    if not new_alerts:
        return
    _ensure_ha_outbox(db)
    for a in new_alerts:
        attrs = {
            "sev": a.get("sev"),
            "data": a.get("data"),
            "key": a.get("key", ""),
            "ts": a.get("ts"),
        }
        db.execute(
            "INSERT INTO ha_outbox(entity, state, attrs, created_ts, attempts, next_attempt_ts) "
            "VALUES (?, ?, ?, ?, 0, 0.0)",
            ("sensor.rfdeck_alert", str(a.get("rule") or ""), json.dumps(attrs), ts),
        )
    _prune_ha_outbox(db, ts)


def _ha_outbox_delete_row(row_id):
    db = _open_db()
    try:
        db.execute("DELETE FROM ha_outbox WHERE id = ?", (row_id,))
        db.commit()
    finally:
        db.close()


def _ha_outbox_reschedule_row(row_id, attempts, next_attempt_ts):
    db = _open_db()
    try:
        db.execute(
            "UPDATE ha_outbox SET attempts = ?, next_attempt_ts = ? WHERE id = ?",
            (attempts, next_attempt_ts, row_id),
        )
        db.commit()
    finally:
        db.close()


def _drain_ha_outbox_once(stop_evt=None):
    """Drain due rows from ha_outbox using short SQLite transactions.

    Returns the number of seconds until the next retry is due, or None if idle.
    """
    base_url = (HA_URL or "").strip().rstrip("/")
    if not base_url or not _read_ha_token():
        return None
    now_mono = time.monotonic()
    if now_mono < _ha_cooldown_until:
        return max(0.01, _ha_cooldown_until - now_mono)

    batch_limit = 32
    while True:
        if stop_evt is not None and stop_evt.is_set():
            return None
        now_wall = time.time()
        try:
            db = _open_db()
            try:
                _ensure_ha_outbox(db)
                _prune_ha_outbox(db, now_wall)
                rows = db.execute(
                    "SELECT id, entity, state, attrs, attempts "
                    "FROM ha_outbox "
                    "WHERE next_attempt_ts <= ? "
                    "ORDER BY id ASC LIMIT ?",
                    (now_wall, batch_limit),
                ).fetchall()
                min_next = None
                if not rows:
                    row_min = db.execute(
                        "SELECT MIN(next_attempt_ts) FROM ha_outbox"
                    ).fetchone()
                    if row_min is not None:
                        min_next = row_min[0]
                db.commit()
            finally:
                db.close()
        except sqlite3.Error:
            return max(0.05, float(HA_BACKOFF_BASE))

        if not rows:
            if min_next is None:
                return None
            return max(0.01, float(min_next) - time.time())

        for row_id, entity, state, attrs_raw, attempts in rows:
            if stop_evt is not None and stop_evt.is_set():
                return None
            try:
                attrs = json.loads(attrs_raw) if isinstance(attrs_raw, str) else {}
            except (TypeError, ValueError):
                try:
                    _ha_outbox_delete_row(row_id)
                except sqlite3.Error:
                    pass
                continue
            now_mono = time.monotonic()
            if now_mono < _ha_cooldown_until:
                return max(0.01, _ha_cooldown_until - now_mono)
            if _ha_deliver(entity, state, attrs):
                try:
                    _ha_outbox_delete_row(row_id)
                except sqlite3.Error:
                    return max(0.05, float(HA_BACKOFF_BASE))
            else:
                if not (HA_URL or "").strip().rstrip("/") or not _read_ha_token():
                    return None
                next_attempts = int(attempts or 0) + 1
                delay = min(
                    float(HA_BACKOFF_MAX),
                    float(HA_BACKOFF_BASE) * (2 ** (next_attempts - 1)),
                )
                next_ts = time.time() + delay
                try:
                    _ha_outbox_reschedule_row(row_id, next_attempts, next_ts)
                except sqlite3.Error:
                    pass
                return max(0.01, delay)

        if len(rows) < batch_limit:
            try:
                db = _open_db()
                try:
                    row_min = db.execute(
                        "SELECT MIN(next_attempt_ts) FROM ha_outbox"
                    ).fetchone()
                    min_next = row_min[0] if row_min is not None else None
                finally:
                    db.close()
            except sqlite3.Error:
                return max(0.05, float(HA_BACKOFF_BASE))
            if min_next is None:
                return None
            return max(0.01, float(min_next) - time.time())


def _ha_worker_loop(q, wake_evt, stop_evt):
    next_wait = None
    while True:
        try:
            item = q.get(timeout=next_wait)
        except queue.Empty:
            if stop_evt.is_set():
                return
            wake_evt.clear()
            next_wait = _drain_ha_outbox_once(stop_evt)
            continue
        try:
            if item is _HA_STOP:
                if not stop_evt.is_set():
                    wake_evt.clear()
                    _drain_ha_outbox_once(stop_evt)
                return
            if item is _HA_WAKE:
                wake_evt.clear()
                next_wait = _drain_ha_outbox_once(stop_evt)
                continue
            entity, state, attrs = item
            _ha_deliver(entity, state, attrs)
        finally:
            q.task_done()
        if wake_evt.is_set() and q.empty() and not stop_evt.is_set():
            wake_evt.clear()
            next_wait = _drain_ha_outbox_once(stop_evt)


def _ensure_ha_worker():
    global _ha_queue, _ha_worker, _ha_wake_event, _ha_stop_event
    with _ha_lock:
        if _ha_queue is None:
            _ha_queue = queue.Queue(maxsize=HA_QUEUE_MAX)
        if _ha_wake_event is None:
            _ha_wake_event = threading.Event()
        if _ha_stop_event is None:
            _ha_stop_event = threading.Event()
        if _ha_worker is None or not _ha_worker.is_alive():
            q = _ha_queue
            wake_evt = _ha_wake_event
            stop_evt = _ha_stop_event
            _ha_worker = threading.Thread(
                target=_ha_worker_loop,
                args=(q, wake_evt, stop_evt),
                name="rf-watchdog-ha-push",
                daemon=True,
            )
            _ha_worker.start()
        return _ha_queue, _ha_wake_event


def wake_ha_worker():
    """Wake the background HA worker to drain due ha_outbox rows without blocking."""
    base_url = (HA_URL or "").strip().rstrip("/")
    if not base_url:
        return False
    q, wake_evt = _ensure_ha_worker()
    wake_evt.set()
    try:
        q.put_nowait(_HA_WAKE)
    except queue.Full:
        pass
    return True


def stop_ha_worker(timeout=5.0, drain=True):
    """Stop the background HA push worker and reset queue/backoff state."""
    global _ha_queue, _ha_worker, _ha_wake_event, _ha_stop_event, _ha_consec_fails, _ha_cooldown_until
    with _ha_lock:
        q = _ha_queue
        t = _ha_worker
        stop_evt = _ha_stop_event
        _ha_queue = None
        _ha_worker = None
        _ha_wake_event = None
        _ha_stop_event = None
    if q is not None:
        if not drain:
            if stop_evt is not None:
                stop_evt.set()
            while True:
                try:
                    q.get_nowait()
                    q.task_done()
                except queue.Empty:
                    break
            try:
                q.put_nowait(_HA_STOP)
            except queue.Full:
                pass
        else:
            try:
                q.put(_HA_STOP, timeout=timeout)
            except queue.Full:
                pass
    if t is not None and t.is_alive():
        t.join(timeout=timeout)
    with _ha_lock:
        _ha_consec_fails = 0
        _ha_cooldown_until = 0.0


def ha_push(entity, state, attrs):
    # Home Assistant REST push; non-blocking ephemeral sink (e.g. sensor.rfdeck_link heartbeats)
    base_url = (HA_URL or "").strip().rstrip("/")
    if not base_url:
        return False
    payload_attrs = dict(attrs) if isinstance(attrs, dict) else attrs
    q, _ = _ensure_ha_worker()
    try:
        q.put_nowait((entity, state, payload_attrs))
        return True
    except queue.Full:
        return False


def normalize_base(base):
    """Normalize baseline structure and migrate legacy list-formatted ssid_bss entries."""
    dirty = False
    if not isinstance(base, dict):
        return {"bssids": {}, "ssid_bss": {}}, True
    if not isinstance(base.get("bssids"), dict):
        base["bssids"] = {}
        dirty = True
    ssid_bss = base.get("ssid_bss")
    if not isinstance(ssid_bss, dict):
        base["ssid_bss"] = {}
        dirty = True
    else:
        for ssid, entries in list(ssid_bss.items()):
            if isinstance(entries, dict):
                continue
            migrated = {}
            if isinstance(entries, list):
                for item in entries:
                    if (
                        isinstance(item, (list, tuple))
                        and len(item) == 2
                        and isinstance(item[0], str)
                        and item[0]
                        and isinstance(item[1], (int, float))
                        and not isinstance(item[1], bool)
                    ):
                        migrated[item[0]] = item[1]
            ssid_bss[ssid] = migrated
            dirty = True
    return base, dirty


_PENDING_ALERTS = []


def _quarantine_corrupt_base(target, reason):
    ts_str = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    backup_path = f"{target}.corrupt.{ts_str}"
    if os.path.exists(backup_path):
        backup_path = f"{target}.corrupt.{ts_str}.{int(time.time() * 1000) % 1000:03d}"
    quarantined = False
    rename_err = None
    try:
        os.replace(target, backup_path)
        fsync_dir(os.path.dirname(os.path.abspath(target)))
        quarantined = True
    except OSError as exc:
        rename_err = exc
    if quarantined:
        msg = f"corrupt baseline ({reason}); quarantined to {backup_path}"
    else:
        msg = (
            f"corrupt baseline ({reason}); quarantine rename to {backup_path} "
            f"failed: {rename_err}"
        )
    print(f"{now()} rf_watchdog: {msg}", file=sys.stderr, flush=True)
    _PENDING_ALERTS.append({
        "ts": now(),
        "sev": "HIGH",
        "rule": "BASELINE_CORRUPT",
        "key": "BASELINE_CORRUPT",
        "data": msg,
    })


def load_base(path=None):
    target = BASE if path is None else path
    try:
        with open(target, "r", encoding="utf-8") as f:
            base = json.load(f)
    except FileNotFoundError:
        return {"bssids": {}, "ssid_bss": {}}, False
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        _quarantine_corrupt_base(target, f"{type(exc).__name__}: {exc}")
        return {"bssids": {}, "ssid_bss": {}}, False
    except OSError as exc:
        print(
            f"{now()} rf_watchdog: failed to read baseline {target} ({type(exc).__name__}): {exc}",
            file=sys.stderr,
            flush=True,
        )
        raise
    if not isinstance(base, dict):
        _quarantine_corrupt_base(target, f"expected JSON object, got {type(base).__name__}")
        return {"bssids": {}, "ssid_bss": {}}, False
    base, dirty = normalize_base(base)
    return base, dirty


def load_alerts(path=None):
    """Hydrate prior valid alert dicts from watchdog_state.json without internal keys."""
    target = OUT if path is None else path
    try:
        with open(target) as f:
            data = json.load(f)
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    raw_alerts = data.get("alerts")
    if not isinstance(raw_alerts, list):
        return []
    hydrated = []
    for item in raw_alerts:
        if not isinstance(item, dict):
            continue
        rule = item.get("rule")
        if not isinstance(rule, str) or not rule.strip():
            continue
        entry = {k: v for k, v in item.items() if k != "_pushed"}
        hydrated.append(entry)
    return hydrated[-200:]


def _open_db(path=None):
    target = DB if path is None else path
    conn = sqlite3.connect(target, timeout=SQLITE_TIMEOUT)
    try:
        conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
    except Exception:
        conn.close()
        raise
    return conn


def _insert_event(db, ts, src, kind, data, has_node_id=None):
    if has_node_id is None:
        has_node_id = table_has_column(db, "events", "node_id")
    if has_node_id:
        db.execute(
            "INSERT INTO events(ts,src,kind,data,node_id) VALUES(?,?,?,?,?)",
            (ts, src, kind, data, get_local_node_id()),
        )
    else:
        db.execute(
            "INSERT INTO events(ts,src,kind,data) VALUES(?,?,?,?)",
            (ts, src, kind, data),
        )


def run_cycle(base, alerts, dirty=False):
    reset_stat = None
    try:
        reset_stat = os.stat(WD_RESET)
    except FileNotFoundError:
        reset_stat = None
    if reset_stat is not None:
        next_base = {"bssids": {}, "ssid_bss": {}}
        next_alerts = [{"ts": now(), "sev": "INFO", "rule": "BASELINE", "data": "cleared by operator"}]
        new_alerts_start = 0
        next_dirty = True
        next_alert_t = {}
    else:
        next_base = copy.deepcopy(base)
        next_alerts = [
            {k: v for k, v in a.items() if k != "_pushed"} if isinstance(a, dict) else a
            for a in copy.deepcopy(alerts)
        ]
        new_alerts_start = len(next_alerts)
        next_dirty = bool(dirty)
        next_alert_t = dict(ALERT_T)
    pending_count = len(_PENDING_ALERTS)
    if pending_count:
        next_alerts.extend(copy.deepcopy(_PENDING_ALERTS[:pending_count]))
    try:
        with open(STATE) as f:
            st = json.load(f)
    except Exception:
        st = {}
    try:
        with open(LTE_STATE) as f:
            st["cells"] = json.load(f).get("cells") or []
    except Exception:
        st["cells"] = []
    db = _open_db()
    try:
        events_has_node_id = table_has_column(db, "events", "node_id")
        rows = _dedupe_wifi_rows(
            db.execute("select bssid,ssid,mhz,rssi,cipher,last from wifi").fetchall()
        )
        ts = time.time()
        wifi_last = {bssid: last for bssid, _, _, _, _, last in rows}
        wifi_live = {(bssid, ssid): (last, cipher) for bssid, ssid, _, _, cipher, last in rows}
        cells = st.get("cells") or []
        lte_exact_last = {}
        lte_pci_last = {}
        lte_pci_earfcns = {}
        for c in cells:
            if not isinstance(c, dict):
                continue
            pci = c.get("pci")
            if pci is None:
                continue
            cell_t = c.get("t")
            if isinstance(cell_t, bool) or not isinstance(cell_t, (int, float)):
                cell_t = None
            e_val = _valid_earfcn(c.get("earfcn"))
            if e_val is not None:
                lk = "L:%s:%s" % (pci, e_val)
                if cell_t is not None:
                    prev_t = lte_exact_last.get(lk)
                    if prev_t is None or cell_t > prev_t:
                        lte_exact_last[lk] = cell_t
                lte_pci_earfcns.setdefault("c:%s" % pci, set()).add(e_val)
            if cell_t is not None:
                ck = "c:%s" % pci
                prev_ct = lte_pci_last.get(ck)
                if prev_ct is None or cell_t > prev_ct:
                    lte_pci_last[ck] = cell_t
        # watchlist rule: watched contact reappearing after >=30m gap -> HIGH
        try:
            wk = set(
                r[0] for r in db.execute("SELECT key FROM watch")
                if isinstance(r[0], str) and r[0].startswith(("w:", "L:", "c:"))
            )
            wl = next_base.get("watch_state")
            if not isinstance(wl, dict):
                wl = {}
            for k in wk:
                evt_data = k
                if k.startswith("w:"):
                    last_seen = wifi_last.get(k[2:])
                elif k.startswith("L:"):
                    last_seen = lte_exact_last.get(k)
                else:
                    last_seen = lte_pci_last.get(k)
                    e_set = lte_pci_earfcns.get(k)
                    if e_set and len(e_set) == 1:
                        evt_data = "L:%s:%s" % (k[2:], next(iter(e_set)))
                if last_seen is None:
                    continue
                prev = wl.get(k, {}).get("last", 0)
                if prev and (last_seen - prev) > 1800 and (ts - last_seen) < 300:
                    _d = {"ts": now(), "sev": "HIGH", "rule": "WATCHLIST_SEEN",
                          "key": "WATCH:" + k,
                          "data": k + " back after %dm offline" % int((last_seen - prev) / 60)}
                    if fresh("WATCHLIST_SEEN", k, alert_t=next_alert_t):
                        next_alerts.append(_d)
                        _insert_event(db, ts, "watch", "WATCHLIST_SEEN", evt_data, has_node_id=events_has_node_id)
                new_entry = {"last": last_seen}
                if wl.get(k) != new_entry:
                    wl[k] = new_entry
                    next_base["watch_state"] = wl
                    next_dirty = True
            for k in list(wl):
                if k not in wk:
                    del wl[k]
                    next_dirty = True
        except sqlite3.OperationalError:
            raise
        except Exception:
            pass

        bssid_to_ssids = {}
        for s_name, s_map in next_base["ssid_bss"].items():
            if isinstance(s_map, dict):
                for b_key in s_map:
                    bssid_to_ssids.setdefault(b_key, set()).add(s_name)

        for bssid, ssid, mhz, rssi, cipher, last in rows:
            if bssid not in next_base["bssids"]:
                next_base["bssids"][bssid] = {"ssid": ssid, "first": last}
                next_dirty = True
                # flood control: cap NEW_BSSID alerts, DB event always logged
                n_nb = sum(1 for a in next_alerts if a.get("rule") == "NEW_BSSID")
                if n_nb < 10:
                    next_alerts.append({"ts": now(), "sev": "INFO", "rule": "NEW_BSSID",
                                        "data": f"{ssid} {bssid} ch{mhz}"})
                _insert_event(db, ts, "wifi", "NEW_BSSID", bssid, has_node_id=events_has_node_id)
            if _is_named_ssid(ssid):
                b_rec = next_base["bssids"].get(bssid)
                if isinstance(b_rec, dict) and b_rec.get("ssid") != ssid:
                    b_rec["ssid"] = ssid
                    next_dirty = True
                prior_ssids = bssid_to_ssids.get(bssid)
                if prior_ssids:
                    for old_ssid in list(prior_ssids):
                        if old_ssid == ssid:
                            continue
                        old_map = next_base["ssid_bss"].get(old_ssid)
                        if isinstance(old_map, dict) and bssid in old_map:
                            del old_map[bssid]
                            if not old_map:
                                del next_base["ssid_bss"][old_ssid]
                            next_dirty = True
                        prior_ssids.discard(old_ssid)
                ssid_map = next_base["ssid_bss"].get(ssid)
                if not isinstance(ssid_map, dict):
                    ssid_map = {}
                    next_base["ssid_bss"][ssid] = ssid_map
                    next_dirty = True
                if last is not None and (ts - last) < EVIL_TWIN_RECENCY_S:
                    tier = _classify_cipher(cipher)
                    for b2, m2 in ssid_map.items():
                        if b2 == bssid:
                            continue
                        peer_info = wifi_live.get((b2, ssid))
                        if peer_info is None:
                            continue
                        b2_last, b2_cipher = peer_info
                        if b2_last is None or (ts - b2_last) >= EVIL_TWIN_RECENCY_S:
                            continue
                        near_chan = (
                            m2 is not None
                            and mhz is not None
                            and abs(m2 - mhz) <= 25
                        )
                        b2_tier = _classify_cipher(b2_cipher)
                        cipher_downgrade = (
                            (tier == "strong" and b2_tier == "weak")
                            or (tier == "weak" and b2_tier == "strong")
                        )
                        if not near_chan and not cipher_downgrade:
                            continue
                        b_lo, b_hi = (bssid, b2) if bssid < b2 else (b2, bssid)
                        key = f"EVIL_TWIN:{ssid}:{b_lo}:{b_hi}"
                        if not any(a.get("key") == key for a in next_alerts):
                            detail = f"{ssid}: {bssid}@{mhz} vs {b2}@{m2}"
                            if cipher_downgrade:
                                detail += f" (cipher {cipher} vs {b2_cipher})"
                            _d = {"ts": now(), "sev": "HIGH", "rule": "EVIL_TWIN",
                                  "key": key, "data": detail}
                            if fresh("EVIL_TWIN", key, alert_t=next_alert_t):
                                next_alerts.append(_d)
                                _insert_event(db, ts, "watchdog", "EVIL_TWIN", _d["data"], has_node_id=events_has_node_id)
                if ssid_map.get(bssid) != mhz:
                    ssid_map[bssid] = mhz
                    next_dirty = True
                bssid_to_ssids.setdefault(bssid, set()).add(ssid)
            if cipher in ("OPEN", "WPA-PSK", "?") and _is_named_ssid(ssid):
                _day = int(ts // 86400)
                _ce = next_base.get("cipher_evt")
                if not isinstance(_ce, dict) or _ce.get(bssid + "|" + cipher) != _day:
                    next_base.setdefault("cipher_evt", {})[bssid + "|" + cipher] = _day
                    next_dirty = True
                    _insert_event(db, ts, "watchdog", "CIPHER_" + cipher, f"{ssid} {bssid}", has_node_id=events_has_node_id)
        if cells:
            for c in cells:
                pci = c.get("pci")
                if pci is None:
                    continue
                tac = c.get("tac")
                key_id = "%s:%s" % (pci, tac if tac is not None else "?")
                if key_id not in next_base.get("cells", {}):
                    next_base.setdefault("cells", {})[key_id] = c.get("t", ts)
                    next_dirty = True
                    next_alerts.append({"ts": now(), "sev": "INFO", "rule": "NEW_CELL",
                                        "key": "CELL:" + key_id,
                                        "data": "PCI %s TAC %s EARFCN %s" % (
                                            pci, tac or "unknown", c.get("earfcn"))})
                    e_val = _valid_earfcn(c.get("earfcn"))
                    evt_cell = "L:%s:%s" % (pci, e_val) if e_val is not None else key_id
                    _insert_event(db, ts, "watchdog", "NEW_CELL", evt_cell, has_node_id=events_has_node_id)
        # --- MIB fingerprint: CELL_RECONFIG / FAKE_STATION (LTE identity layer)
        mob = None
        try:
            with open(MIB_OBS) as f:
                mob = json.load(f)
        except (OSError, ValueError):
            pass
        fp = mob.get("last") if isinstance(mob, dict) else None
        if isinstance(fp, dict) and fp:
            prev = next_base.get("mib")
            if prev is None:
                next_base["mib"] = fp
                next_dirty = True
                next_alerts.append({"ts": now(), "sev": "INFO", "rule": "MIB_BASELINE",
                                    "key": "MIB",
                                    "data": "dl_bw %s phich %s partEARFCN %s" % (
                                        fp.get("dl_bw"), fp.get("phich"),
                                        fp.get("part_earfcn"))})
            elif prev != fp:
                prev_d = prev if isinstance(prev, dict) else {}
                _d = {"ts": now(), "sev": "HIGH", "rule": "CELL_RECONFIG",
                      "key": "MIB",
                      "data": "MIB fingerprint changed: dl_bw %s->%s phich %s->%s partEARFCN %s->%s" % (
                          prev_d.get("dl_bw"), fp.get("dl_bw"),
                          prev_d.get("phich"), fp.get("phich"),
                          prev_d.get("part_earfcn"), fp.get("part_earfcn"))}
                if fresh("CELL_RECONFIG", _d.get("data", ""), alert_t=next_alert_t):
                    next_alerts.append(_d)
                reconfig_payload = dict(fp)
                rc_pci = mob.get("pci") if isinstance(mob, dict) else None
                rc_earfcn = _valid_earfcn(mob.get("earfcn")) if isinstance(mob, dict) else None
                if rc_earfcn is None and cells:
                    valid_cells = [
                        c for c in cells
                        if isinstance(c, dict) and _valid_earfcn(c.get("earfcn")) is not None
                    ]
                    if rc_pci is not None:
                        matched = [c for c in valid_cells if c.get("pci") == rc_pci]
                        if matched:
                            valid_cells = matched
                    if valid_cells:
                        active = max(
                            valid_cells,
                            key=lambda c: (
                                c.get("mib_t") if isinstance(c.get("mib_t"), (int, float)) else 0,
                                c.get("t") if isinstance(c.get("t"), (int, float)) else 0,
                            ),
                        )
                        rc_earfcn = _valid_earfcn(active.get("earfcn"))
                        if rc_pci is None:
                            rc_pci = active.get("pci")
                if rc_pci is not None and "pci" not in reconfig_payload:
                    reconfig_payload["pci"] = rc_pci
                if rc_earfcn is not None and _valid_earfcn(reconfig_payload.get("earfcn")) is None:
                    reconfig_payload["earfcn"] = rc_earfcn
                _insert_event(db, ts, "watchdog", "CELL_RECONFIG", json.dumps(reconfig_payload), has_node_id=events_has_node_id)
                next_base["mib"] = fp
                next_dirty = True
        # --- paging volume: attach/paging traffic evidence per window
        try:
            with open(PAGING_OBS) as f:
                pob = json.load(f)
            if pob.get("recs", 0) > 0 and next_base.get("paging_recs") and \
                    pob["recs"] > 5 * next_base.get("paging_recs", 0):
                next_alerts.append({"ts": now(), "sev": "INFO", "rule": "PAGING_SPIKE",
                                    "key": "PAGING",
                                    "data": "paging records %s vs baseline %s" % (
                                        pob["recs"], next_base.get("paging_recs"))})
            new_paging_recs = pob.get("recs", next_base.get("paging_recs", 0))
            if "paging_recs" not in next_base or next_base.get("paging_recs") != new_paging_recs:
                next_base["paging_recs"] = new_paging_recs
                next_dirty = True
        except Exception:
            pass
        new_alerts = next_alerts[new_alerts_start:]
        _enqueue_ha_outbox(db, new_alerts, ts)
        db.commit()
    finally:
        db.close()
    # persist OUT and BASE first, then append ledger, push ephemeral heartbeat, and wake HA outbox worker
    new_ledger_alerts = [format_ledger_alert(a) for a in new_alerts]
    global _hb
    next_hb = _hb + 1
    send_heartbeat = (next_hb % 6 == 1)
    next_alerts = next_alerts[-200:]
    atomic_write_json(
        OUT,
        {
            "ts": now(),
            "watch": "LIVE",
            "rules_active": [
                "NEW_BSSID",
                "EVIL_TWIN",
                "OPEN_CIPHER",
                "LTE:CELLWATCH_ACTIVE" if cells else "LTE:ARMED_NO_SIM",
            ],
            "alerts": next_alerts[-50:],
            "baseline_bssids": len(next_base["bssids"]),
        },
    )
    if next_dirty:
        atomic_write_json(BASE, next_base)
    if reset_stat is not None:
        try:
            cur_stat = os.stat(WD_RESET)
            if _same_file_stat(reset_stat, cur_stat):
                os.unlink(WD_RESET)
                fsync_dir(os.path.dirname(os.path.abspath(WD_RESET)))
        except FileNotFoundError:
            pass
    if pending_count:
        del _PENDING_ALERTS[:pending_count]
    ALERT_T.clear()
    ALERT_T.update(next_alert_t)
    _hb = next_hb
    if new_ledger_alerts:
        append_alerts_jsonl(new_ledger_alerts)
    if send_heartbeat:
        ha_push("sensor.rfdeck_link", "LIVE", {"deck": "tb-x704v", "cycle": ts})
    wake_ha_worker()
    return next_base, next_alerts, next_dirty


def main():
    try:
        init_ha_outbox()
    except sqlite3.Error as exc:
        print(
            f"{now()} rf_watchdog ha_outbox init deferred ({type(exc).__name__}): {exc}",
            file=sys.stderr,
            flush=True,
        )
    wake_ha_worker()
    base, dirty = load_base()
    alerts = load_alerts()
    consec_errs = 0
    while True:
        try:
            base, alerts, _ = run_cycle(base, alerts, dirty=dirty)
            dirty = False
            consec_errs = 0
            delay = CYCLE
        except Exception as exc:
            consec_errs += 1
            delay = min(LOOP_BACKOFF_MAX, LOOP_BACKOFF_BASE * (2 ** (consec_errs - 1)))
            print(
                f"{now()} rf_watchdog cycle error ({type(exc).__name__}): {exc}; retrying in {delay:.1f}s",
                file=sys.stderr,
                flush=True,
            )
        time.sleep(delay)

if __name__ == "__main__":
    main()
