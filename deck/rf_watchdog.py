#!/usr/bin/env python3
# rf_watchdog.py - STAGE2 alert engine. Reads live feeds; never invents.
# Wi-Fi rules (LIVE now): NEW_BSSID, EVIL_TWIN (same SSID, diff BSSID, same/adjacent chan),
# OPEN_CIPHER on named SSID. LTE rules (armed; active when sim=READY): UNSEEN_PCI_TAC,
# RAT_DOWNGRADE, RSRP_DROP>15dB. BLE tracker rule dormant (STANDBY_STACK_LOCKED).
import copy, json, os, queue, sqlite3, sys, threading, time, urllib.request

DB = "/root/deck/rf.db"
STATE = "/data/adb/edge-core/deck_state.json"
BASE = "/root/deck/watchdog.json"
OUT = "/data/adb/edge-core/watchdog_state.json"
WD_RESET = "/data/adb/edge-core/wd_reset"
LTE_STATE = "/data/adb/edge-core/lte_state.json"
MIB_OBS = "/data/adb/edge-core/mib_obs.json"
PAGING_OBS = "/data/adb/edge-core/paging_obs.json"
HA_URL = os.environ.get("HA_URL", "http://192.168.137.1:8123")  # operator-authoritative; old HA IPs are banned, do not reintroduce
HA_TOKEN_FILE = "/root/deck/ha_token"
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
WIFI_RETENTION_S = 30 * 86400
CELL_RETENTION_S = 7 * 86400
CELL_REFRESH_S = 86400
try:
    from lab.runtime import MIN_SYNCED_EPOCH_S
except ImportError:  # pragma: no cover - package import path
    try:
        from deck.lab.runtime import MIN_SYNCED_EPOCH_S
    except ImportError:
        MIN_SYNCED_EPOCH_S = 1_577_836_800.0
IGNORED_SSIDS = frozenset({"<hidden>", "<unknown ssid>"})
_hb = 0


def _is_named_ssid(ssid):
    if not ssid:
        return False
    norm = str(ssid).strip()
    if len(norm) >= 2 and norm[0] == '"' and norm[-1] == '"':
        norm = norm[1:-1].strip()
    return bool(norm) and norm.lower() not in IGNORED_SSIDS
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

def _read_ha_token():
    try:
        with open(HA_TOKEN_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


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
        bssids = base["bssids"]
        bssid_ssids = {}
        for ssid, entries in ssid_bss.items():
            for bssid in entries:
                bssid_ssids.setdefault(bssid, []).append(ssid)
        for bssid, ssids in bssid_ssids.items():
            b_entry = bssids.get(bssid)
            has_known = isinstance(b_entry, dict) and "ssid" in b_entry
            known_ssid = b_entry.get("ssid") if has_known else None
            if has_known:
                keep_ssid = known_ssid if (_is_named_ssid(known_ssid) and known_ssid in ssids) else None
            elif len(ssids) > 1:
                keep_ssid = ssids[-1]
            else:
                continue
            for ssid in ssids:
                if ssid == keep_ssid:
                    continue
                bucket = ssid_bss.get(ssid)
                if isinstance(bucket, dict) and bssid in bucket:
                    del bucket[bssid]
                    if not bucket:
                        del ssid_bss[ssid]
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
        rows = db.execute("select bssid,ssid,mhz,rssi,cipher,last from wifi").fetchall()
        ts = time.time()
        wifi_live = {bssid: (ssid, last) for bssid, ssid, _, _, _, last in rows}
        # watchlist rule: watched contact reappearing after >=30m gap -> HIGH
        try:
            wk = set(r[0] for r in db.execute("SELECT key FROM watch") if r[0].startswith("w:"))
            wl = next_base.get("watch_state")
            if not isinstance(wl, dict):
                wl = {}
            for k in wk:
                live = wifi_live.get(k[2:])
                last_seen = live[1] if live is not None else None
                if last_seen is None:
                    continue
                prev = wl.get(k, {}).get("last", 0)
                if prev and (last_seen - prev) > 1800 and (ts - last_seen) < 300:
                    _d = {"ts": now(), "sev": "HIGH", "rule": "WATCHLIST_SEEN",
                          "key": "WATCH:" + k,
                          "data": k + " back after %dm offline" % int((last_seen - prev) / 60)}
                    if fresh("WATCHLIST_SEEN", k, alert_t=next_alert_t):
                        next_alerts.append(_d)
                        db.execute("INSERT INTO events VALUES(?,?,?,?)",
                                   (ts, "watch", "WATCHLIST_SEEN", k))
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

        for bssid, ssid, mhz, rssi, cipher, last in rows:
            if bssid not in next_base["bssids"]:
                next_base["bssids"][bssid] = {"ssid": ssid, "first": last}
                next_dirty = True
                # flood control: cap NEW_BSSID alerts, DB event always logged
                n_nb = sum(1 for a in next_alerts if a.get("rule") == "NEW_BSSID")
                if n_nb < 10:
                    next_alerts.append({"ts": now(), "sev": "INFO", "rule": "NEW_BSSID",
                                        "data": f"{ssid} {bssid} ch{mhz}"})
                db.execute("insert into events values(?,?,?,?)",
                           (ts, "wifi", "NEW_BSSID", bssid))
            else:
                b_entry = next_base["bssids"][bssid]
                prev_ssid = b_entry.get("ssid") if isinstance(b_entry, dict) else None
                if not isinstance(b_entry, dict):
                    next_base["bssids"][bssid] = {"ssid": ssid, "first": last}
                    next_dirty = True
                elif prev_ssid != ssid:
                    b_entry["ssid"] = ssid
                    next_dirty = True
                if prev_ssid != ssid and prev_ssid is not None:
                    prev_map = next_base["ssid_bss"].get(prev_ssid)
                    if isinstance(prev_map, dict) and bssid in prev_map:
                        del prev_map[bssid]
                        if not prev_map:
                            del next_base["ssid_bss"][prev_ssid]
                        next_dirty = True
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
                        b2_live = wifi_live.get(b2)
                        if b2_live is None:
                            continue
                        b2_ssid, b2_last = b2_live
                        if b2_ssid != ssid or b2_last is None or (ts - b2_last) >= EVIL_TWIN_RECENCY_S:
                            continue
                        b_lo, b_hi = (bssid, b2) if bssid < b2 else (b2, bssid)
                        key = f"EVIL_TWIN:{ssid}:{b_lo}:{b_hi}"
                        if not any(a.get("key") == key for a in next_alerts):
                            _d = {"ts": now(), "sev": "HIGH", "rule": "EVIL_TWIN",
                                  "key": key, "data": f"{ssid}: {bssid}@{mhz} vs {b2}@{m2}"}
                            if fresh("EVIL_TWIN", key, alert_t=next_alert_t):
                                next_alerts.append(_d)
                                db.execute("INSERT INTO events VALUES(?,?,?,?)",
                                           (ts, "watchdog", "EVIL_TWIN", _d["data"]))
                if ssid_map.get(bssid) != mhz:
                    ssid_map[bssid] = mhz
                    next_dirty = True
            if cipher in ("OPEN", "WPA-PSK", "?") and _is_named_ssid(ssid):
                _day = int(ts // 86400)
                _ce = next_base.get("cipher_evt")
                if not isinstance(_ce, dict) or _ce.get(bssid + "|" + cipher) != _day:
                    next_base.setdefault("cipher_evt", {})[bssid + "|" + cipher] = _day
                    next_dirty = True
                    db.execute("insert into events values(?,?,?,?)",
                               (ts, "watchdog", "CIPHER_" + cipher, f"{ssid} {bssid}"))
        if ts >= MIN_SYNCED_EPOCH_S:
            wifi_cutoff = ts - WIFI_RETENTION_S
            pruned_bssids = set()
            for bssid, b_entry in list(next_base["bssids"].items()):
                if bssid in wifi_live:
                    continue
                first_ts = b_entry.get("first") if isinstance(b_entry, dict) else None
                if (
                    isinstance(first_ts, (int, float))
                    and not isinstance(first_ts, bool)
                    and first_ts >= MIN_SYNCED_EPOCH_S
                    and first_ts < wifi_cutoff
                ):
                    del next_base["bssids"][bssid]
                    pruned_bssids.add(bssid)
                    next_dirty = True
            if pruned_bssids:
                for s_key, s_map in list(next_base["ssid_bss"].items()):
                    if not isinstance(s_map, dict):
                        continue
                    to_del = [b for b in s_map if b in pruned_bssids]
                    if to_del:
                        for b in to_del:
                            del s_map[b]
                        if not s_map:
                            del next_base["ssid_bss"][s_key]
        cells = st.get("cells") or []
        active_cells = set()
        if cells:
            for c in cells:
                pci = c.get("pci")
                if pci is None:
                    continue
                tac = c.get("tac")
                key_id = "%s:%s" % (pci, tac if tac is not None else "?")
                active_cells.add(key_id)
                raw_cell_t = c.get("t")
                cell_t = raw_cell_t if isinstance(raw_cell_t, (int, float)) and not isinstance(raw_cell_t, bool) else ts
                base_cells = next_base.get("cells")
                if not isinstance(base_cells, dict):
                    base_cells = {}
                    next_base["cells"] = base_cells
                if key_id not in base_cells:
                    base_cells[key_id] = cell_t
                    next_dirty = True
                    next_alerts.append({"ts": now(), "sev": "INFO", "rule": "NEW_CELL",
                                        "key": "CELL:" + key_id,
                                        "data": "PCI %s TAC %s EARFCN %s" % (
                                            pci, tac or "unknown", c.get("earfcn"))})
                    db.execute("insert into events values(?,?,?,?)",
                               (ts, "watchdog", "NEW_CELL", key_id))
                else:
                    prev_t = base_cells[key_id]
                    if (
                        not isinstance(prev_t, (int, float))
                        or isinstance(prev_t, bool)
                        or (cell_t - prev_t) >= CELL_REFRESH_S
                    ):
                        base_cells[key_id] = cell_t
                        next_dirty = True
        if ts >= MIN_SYNCED_EPOCH_S:
            base_cells = next_base.get("cells")
            if isinstance(base_cells, dict):
                cell_cutoff = ts - CELL_RETENTION_S
                for key_id, prev_t in list(base_cells.items()):
                    if key_id in active_cells:
                        continue
                    if (
                        isinstance(prev_t, (int, float))
                        and not isinstance(prev_t, bool)
                        and prev_t >= MIN_SYNCED_EPOCH_S
                        and prev_t < cell_cutoff
                    ):
                        del base_cells[key_id]
                        next_dirty = True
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
                db.execute("insert into events values(?,?,?,?)",
                           (ts, "watchdog", "CELL_RECONFIG", json.dumps(fp)))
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
        db.commit()
    finally:
        db.close()
    # collect unpushed alerts and heartbeat, persist OUT and BASE first, then dispatch HA pushes
    pending_pushes = []
    for a in next_alerts:
        if "_pushed" not in a:
            a["_pushed"] = ts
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
    for entity, state, attrs in pending_pushes:
        ha_push(entity, state, attrs)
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
