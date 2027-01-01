#!/usr/bin/env python3
# rf_watchdog.py - STAGE2 alert engine. Reads live feeds; never invents.
# Wi-Fi rules (LIVE now): NEW_BSSID, EVIL_TWIN (same SSID, diff BSSID, same/adjacent chan),
# OPEN_CIPHER on named SSID. LTE rules (armed; active when sim=READY): UNSEEN_PCI_TAC,
# RAT_DOWNGRADE, RSRP_DROP>15dB. BLE tracker rule dormant (STANDBY_STACK_LOCKED).
import copy, json, math, os, queue, sqlite3, sys, threading, time, urllib.request

_DECK_DIR = os.path.dirname(os.path.abspath(__file__))
if _DECK_DIR and _DECK_DIR not in sys.path:
    sys.path.insert(0, _DECK_DIR)
try:
    from rfdb_fleet import get_local_node_id, table_has_column
except ImportError:  # pragma: no cover - package import path
    from deck.rfdb_fleet import get_local_node_id, table_has_column
try:
    from state_io import RotatingJsonlWriter
except ImportError:  # pragma: no cover - package import path
    from deck.state_io import RotatingJsonlWriter

DB = "/root/deck/rf.db"
STATE = "/data/adb/edge-core/deck_state.json"
BASE = "/root/deck/watchdog.json"
OUTBOX = None
OUTBOX_MAX = 1000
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
HA_OK = "/data/adb/edge-core/ha_ok"
HA_TIMEOUT = 2
HA_QUEUE_MAX = 64
HA_BACKOFF_BASE = 5.0
HA_BACKOFF_MAX = 60.0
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
_ha_consec_fails = 0
_ha_cooldown_until = 0.0
_HA_STOP = object()

ALERT_T = {}
def fresh(rule, key, cool=900, alert_t=None):
    import hashlib
    target = ALERT_T if alert_t is None else alert_t
    k = rule + "|" + hashlib.sha1(str(key).encode()).hexdigest()[:12]
    t = time.time()
    if t - target.get(k, 0) < cool:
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

def now(): return time.strftime("%FT%T%z")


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
    try:
        with open(HA_OK, "a", encoding="utf-8"):
            pass
        os.utime(HA_OK, None)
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
        return
    base_url = (HA_URL or "").strip().rstrip("/")
    if not base_url:
        return
    tok = _read_ha_token()
    if not tok:
        return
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
    except Exception:
        _ha_consec_fails += 1
        delay = min(HA_BACKOFF_MAX, HA_BACKOFF_BASE * (2 ** (_ha_consec_fails - 1)))
        _ha_cooldown_until = time.monotonic() + delay


def _ha_worker_loop(q):
    while True:
        item = q.get()
        try:
            if item is _HA_STOP:
                return
            entity, state, attrs = item
            _ha_deliver(entity, state, attrs)
        finally:
            q.task_done()


def _ensure_ha_worker():
    global _ha_queue, _ha_worker
    with _ha_lock:
        if _ha_queue is None:
            _ha_queue = queue.Queue(maxsize=HA_QUEUE_MAX)
        if _ha_worker is None or not _ha_worker.is_alive():
            q = _ha_queue
            _ha_worker = threading.Thread(
                target=_ha_worker_loop,
                args=(q,),
                name="rf-watchdog-ha-push",
                daemon=True,
            )
            _ha_worker.start()
        return _ha_queue


def stop_ha_worker(timeout=5.0, drain=True):
    """Stop the background HA push worker and reset queue/backoff state."""
    global _ha_queue, _ha_worker, _ha_consec_fails, _ha_cooldown_until
    with _ha_lock:
        q = _ha_queue
        t = _ha_worker
        _ha_queue = None
        _ha_worker = None
    if q is not None:
        if not drain:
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
    # Home Assistant REST push; non-blocking best-effort sink for phone-side alerting
    base_url = (HA_URL or "").strip().rstrip("/")
    if not base_url:
        return False
    payload_attrs = dict(attrs) if isinstance(attrs, dict) else attrs
    q = _ensure_ha_worker()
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


def load_base(path=None):
    target = BASE if path is None else path
    base = {"bssids": {}, "ssid_bss": {}}
    loaded = False
    try:
        with open(target) as f:
            base = json.load(f)
        loaded = True
    except Exception:
        pass
    base, dirty = normalize_base(base)
    return base, (dirty if loaded else False)


def load_alerts(path=None):
    """Hydrate prior valid alert dicts from watchdog_state.json and mark them pushed."""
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
    pushed_ts = time.time()
    for item in raw_alerts:
        if not isinstance(item, dict):
            continue
        rule = item.get("rule")
        if not isinstance(rule, str) or not rule.strip():
            continue
        entry = dict(item)
        if "_pushed" not in entry:
            entry["_pushed"] = pushed_ts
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


def _outbox_path(path=None):
    if path is not None:
        return path
    if OUTBOX is not None:
        return OUTBOX
    base_dir = os.path.dirname(BASE) or "."
    return os.path.join(base_dir, "watchdog_outbox.json")


def _bound_outbox(events):
    try:
        cap = max(0, int(OUTBOX_MAX))
    except (TypeError, ValueError):
        cap = 1000
    if cap == 0:
        return [], len(events)
    if len(events) > cap:
        dropped = len(events) - cap
        return events[-cap:], dropped
    return list(events), 0


def load_outbox(path=None):
    """Load and validate queued SQLite event tuples from the durable outbox file."""
    target = _outbox_path(path)
    try:
        with open(target, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return []
    if not isinstance(raw, list):
        return []
    valid = []
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) != 4:
            continue
        ev_ts, src, kind, data = item
        ts_num = _finite_num(ev_ts)
        if ts_num is None or not isinstance(src, str) or not isinstance(kind, str):
            continue
        valid.append((ts_num, src, kind, "" if data is None else str(data)))
    bounded, _ = _bound_outbox(valid)
    return bounded


def _save_outbox(events, path=None):
    """Atomically persist the bounded event outbox to disk via os.replace."""
    target = _outbox_path(path)
    bounded, _ = _bound_outbox(events)
    tmp = target + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump([[ev_ts, src, kind, data] for ev_ts, src, kind, data in bounded], f)
    os.replace(tmp, target)
    return bounded


def _flush_outbox(db, events, has_node_id=None):
    """Flush queued events into rf.db in a single transaction (executemany + commit).

    Delivery semantics: at-least-once. The outbox is durably persisted before
    db.commit() and truncated atomically only after db.commit() succeeds. A
    crash between db.commit() and outbox truncation will replay those events on
    restart rather than drop them, without altering the events table schema.
    """
    if not events:
        return
    if has_node_id is None:
        has_node_id = table_has_column(db, "events", "node_id")
    if has_node_id:
        node_id = get_local_node_id()
        db.executemany(
            "INSERT INTO events(ts,src,kind,data,node_id) VALUES(?,?,?,?,?)",
            [(ev_ts, src, kind, data, node_id) for ev_ts, src, kind, data in events],
        )
    else:
        db.executemany(
            "INSERT INTO events(ts,src,kind,data) VALUES(?,?,?,?)",
            events,
        )
    db.commit()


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
        next_dirty = True
        next_alert_t = {}
    else:
        next_base = copy.deepcopy(base)
        next_alerts = copy.deepcopy(alerts)
        next_dirty = bool(dirty)
        next_alert_t = dict(ALERT_T)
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
        # Phase 1: read-only SQLite queries (WAL-compatible; never mutates caller inputs on failure)
        events_has_node_id = table_has_column(db, "events", "node_id")
        rows = _dedupe_wifi_rows(
            db.execute("select bssid,ssid,mhz,rssi,cipher,last from wifi").fetchall()
        )
        watch_keys = None
        try:
            watch_keys = set(
                r[0] for r in db.execute("SELECT key FROM watch")
                if isinstance(r[0], str) and r[0].startswith(("w:", "L:", "c:"))
            )
        except sqlite3.OperationalError:
            raise
        except Exception:
            watch_keys = None

        # Phase 2: pure in-memory rule evaluation on staged copies; collect emitted SQLite events
        ts = time.time()
        pending_events = []
        wifi_last = {bssid: last for bssid, _, _, _, _, last in rows}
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
        if watch_keys is not None:
            try:
                wl = next_base.get("watch_state")
                if not isinstance(wl, dict):
                    wl = {}
                for k in watch_keys:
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
                            pending_events.append((ts, "watch", "WATCHLIST_SEEN", evt_data))
                    new_entry = {"last": last_seen}
                    if wl.get(k) != new_entry:
                        wl[k] = new_entry
                        next_base["watch_state"] = wl
                        next_dirty = True
                for k in list(wl):
                    if k not in watch_keys:
                        del wl[k]
                        next_dirty = True
            except Exception:
                pass

        for bssid, ssid, mhz, rssi, cipher, last in rows:
            if bssid not in next_base["bssids"]:
                next_base["bssids"][bssid] = {"ssid": ssid, "first": last}
                next_dirty = True
                # flood control: cap NEW_BSSID alerts, DB event always logged
                n_nb = sum(1 for a in next_alerts if a.get("rule") == "NEW_BSSID")
                if n_nb < 10:
                    next_alerts.append({"ts": now(), "sev": "INFO", "rule": "NEW_BSSID",
                                        "data": f"{ssid} {bssid} ch{mhz}"})
                pending_events.append((ts, "wifi", "NEW_BSSID", bssid))
            if _is_named_ssid(ssid):
                ssid_map = next_base["ssid_bss"].get(ssid)
                if not isinstance(ssid_map, dict):
                    ssid_map = {}
                    next_base["ssid_bss"][ssid] = ssid_map
                    next_dirty = True
                if last is not None and (ts - last) < EVIL_TWIN_RECENCY_S:
                    for b2, m2 in ssid_map.items():
                        if b2 == bssid or m2 is None or mhz is None or abs(m2 - mhz) > 25:
                            continue
                        b2_last = wifi_last.get(b2)
                        if b2_last is None or (ts - b2_last) >= EVIL_TWIN_RECENCY_S:
                            continue
                        b_lo, b_hi = (bssid, b2) if bssid < b2 else (b2, bssid)
                        key = f"EVIL_TWIN:{ssid}:{b_lo}:{b_hi}"
                        if not any(a.get("key") == key for a in next_alerts):
                            _d = {"ts": now(), "sev": "HIGH", "rule": "EVIL_TWIN",
                                  "key": key, "data": f"{ssid}: {bssid}@{mhz} vs {b2}@{m2}"}
                            if fresh("EVIL_TWIN", key, alert_t=next_alert_t):
                                next_alerts.append(_d)
                                pending_events.append((ts, "watchdog", "EVIL_TWIN", _d["data"]))
                if ssid_map.get(bssid) != mhz:
                    ssid_map[bssid] = mhz
                    next_dirty = True
            if cipher in ("OPEN", "WPA-PSK", "?") and _is_named_ssid(ssid):
                _day = int(ts // 86400)
                _ce = next_base.get("cipher_evt")
                if not isinstance(_ce, dict) or _ce.get(bssid + "|" + cipher) != _day:
                    next_base.setdefault("cipher_evt", {})[bssid + "|" + cipher] = _day
                    next_dirty = True
                    pending_events.append((ts, "watchdog", "CIPHER_" + cipher, f"{ssid} {bssid}"))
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
                    pending_events.append((ts, "watchdog", "NEW_CELL", evt_cell))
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
                pending_events.append((ts, "watchdog", "CELL_RECONFIG", json.dumps(reconfig_payload)))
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

        # Phase 3: merge durable outbox, enforce capacity, persist OUT/BASE/OUTBOX atomically
        outbox_events = load_outbox()
        outbox_dirty = False
        if pending_events:
            outbox_events.extend(pending_events)
            outbox_dirty = True
        outbox_events, dropped = _bound_outbox(outbox_events)
        if dropped > 0:
            outbox_dirty = True
            try:
                sys.stderr.write(
                    f"{now()} rf_watchdog: outbox cap ({OUTBOX_MAX}) exceeded; "
                    f"dropped {dropped} oldest queued event(s)\n"
                )
                sys.stderr.flush()
            except Exception:
                pass

        pending_pushes = []
        new_ledger_alerts = []
        for a in next_alerts:
            if "_pushed" not in a:
                a["_pushed"] = ts
                new_ledger_alerts.append(format_ledger_alert(a))
                pending_pushes.append((
                    "sensor.rfdeck_alert",
                    a.get("rule"),
                    {"sev": a.get("sev"), "data": a.get("data"),
                     "key": a.get("key", ""), "ts": a.get("ts")},
                ))
        global _hb
        next_hb = _hb + 1
        if next_hb % 6 == 1:
            pending_pushes.append(("sensor.rfdeck_link", "LIVE", {"deck": "tb-x704v", "cycle": ts}))
        next_alerts = next_alerts[-200:]
        tmp = OUT + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"ts": now(), "watch": "LIVE", "rules_active":
                       ["NEW_BSSID", "EVIL_TWIN", "OPEN_CIPHER",
                        "LTE:CELLWATCH_ACTIVE" if cells else "LTE:ARMED_NO_SIM"],
                       "alerts": next_alerts[-50:], "baseline_bssids": len(next_base["bssids"])}, f)
        os.replace(tmp, OUT)
        if next_dirty:
            tmp = BASE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(next_base, f)
            os.replace(tmp, BASE)
        if outbox_dirty:
            _save_outbox(outbox_events)

        # Phase 4: unlink WD_RESET, commit in-memory state, append ledger & dispatch HA pushes
        if reset_stat is not None:
            try:
                cur_stat = os.stat(WD_RESET)
                if _same_file_stat(reset_stat, cur_stat):
                    os.unlink(WD_RESET)
            except FileNotFoundError:
                pass
        ALERT_T.clear()
        ALERT_T.update(next_alert_t)
        _hb = next_hb
        if new_ledger_alerts:
            append_alerts_jsonl(new_ledger_alerts)
        for entity, state, attrs in pending_pushes:
            ha_push(entity, state, attrs)

        # Phase 5: flush queued outbox events into rf.db in a single transaction
        if outbox_events:
            try:
                _flush_outbox(db, outbox_events, has_node_id=events_has_node_id)
            except sqlite3.OperationalError as exc:
                try:
                    db.rollback()
                except Exception:
                    pass
                try:
                    sys.stderr.write(
                        f"{now()} rf_watchdog: sqlite event flush failed ({exc}); "
                        f"retaining {len(outbox_events)} queued event(s) in outbox\n"
                    )
                    sys.stderr.flush()
                except Exception:
                    pass
            else:
                try:
                    _save_outbox([])
                except OSError as exc:
                    try:
                        sys.stderr.write(
                            f"{now()} rf_watchdog: outbox clear failed after sqlite commit ({exc})\n"
                        )
                        sys.stderr.flush()
                    except Exception:
                        pass
    finally:
        db.close()
    return next_base, next_alerts, next_dirty


def main():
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
