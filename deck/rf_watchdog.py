#!/usr/bin/env python3
# rf_watchdog.py - STAGE2 alert engine. Reads live feeds; never invents.
# Wi-Fi rules (LIVE now): NEW_BSSID, EVIL_TWIN (same SSID, diff BSSID, same/adjacent chan),
# OPEN_CIPHER on named SSID. LTE rules (armed; active when sim=READY): UNSEEN_PCI_TAC,
# RAT_DOWNGRADE, RSRP_DROP>15dB. BLE tracker rule dormant (STANDBY_STACK_LOCKED).
import json, os, queue, sqlite3, sys, threading, time, urllib.request

_DECK_DIR = os.path.dirname(os.path.abspath(__file__))
if _DECK_DIR not in sys.path:
    sys.path.insert(0, _DECK_DIR)
from rf_keys import normalize_bssid, normalize_cipher_evt_key, normalize_contact_key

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
def fresh(rule, key, cool=900):
    import hashlib
    k = rule + "|" + hashlib.sha1(str(key).encode()).hexdigest()[:12]
    t = time.time()
    if t - ALERT_T.get(k, 0) < cool:
        return False
    ALERT_T[k] = t
    return True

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


def _is_num(val):
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def normalize_base(base):
    """Normalize baseline structure, fold Wi-Fi keys to lowercase, and migrate legacy ssid_bss lists."""
    dirty = False
    if not isinstance(base, dict):
        return {"bssids": {}, "ssid_bss": {}}, True

    raw_bssids = base.get("bssids")
    if not isinstance(raw_bssids, dict):
        base["bssids"] = {}
        dirty = True
    else:
        folded_bssids = {}
        bssid_dirty = False
        for b, info in raw_bssids.items():
            b_norm = normalize_bssid(b)
            if not b_norm:
                bssid_dirty = True
                continue
            if b != b_norm:
                bssid_dirty = True
            entry = dict(info) if isinstance(info, dict) else {}
            if b_norm not in folded_bssids:
                folded_bssids[b_norm] = entry
            else:
                bssid_dirty = True
                cur = folded_bssids[b_norm]
                cur_first = cur.get("first")
                new_first = entry.get("first")
                if _is_num(new_first) and (not _is_num(cur_first) or new_first < cur_first):
                    cur["first"] = new_first
                # Prefer canonical key's ssid or a non-empty ssid from the newer entry.
                if b == b_norm and entry.get("ssid"):
                    cur["ssid"] = entry["ssid"]
                elif not cur.get("ssid") and entry.get("ssid"):
                    cur["ssid"] = entry["ssid"]
        if bssid_dirty:
            base["bssids"] = folded_bssids
            dirty = True

    ssid_bss = base.get("ssid_bss")
    if not isinstance(ssid_bss, dict):
        base["ssid_bss"] = {}
        dirty = True
    else:
        for ssid, entries in list(ssid_bss.items()):
            if isinstance(entries, dict):
                folded = {}
                entry_dirty = False
                for b, mhz in entries.items():
                    b_norm = normalize_bssid(b)
                    if not b_norm:
                        entry_dirty = True
                        continue
                    if b != b_norm:
                        entry_dirty = True
                    if b_norm not in folded:
                        folded[b_norm] = mhz
                    else:
                        entry_dirty = True
                        # Prefer canonical lowercase entry's mhz if present, else non-None numeric.
                        if b == b_norm and mhz is not None:
                            folded[b_norm] = mhz
                        elif folded[b_norm] is None and mhz is not None:
                            folded[b_norm] = mhz
                if entry_dirty:
                    ssid_bss[ssid] = folded
                    dirty = True
                continue
            migrated = {}
            if isinstance(entries, list):
                for item in entries:
                    if (
                        isinstance(item, (list, tuple))
                        and len(item) == 2
                        and isinstance(item[0], str)
                        and item[0]
                        and _is_num(item[1])
                    ):
                        b_norm = normalize_bssid(item[0])
                        if b_norm:
                            migrated[b_norm] = item[1]
            ssid_bss[ssid] = migrated
            dirty = True

    if "watch_state" in base:
        raw_wl = base.get("watch_state")
        if not isinstance(raw_wl, dict):
            base["watch_state"] = {}
            dirty = True
        else:
            folded_wl = {}
            wl_dirty = False
            for k, val in raw_wl.items():
                k_norm = normalize_contact_key(k)
                if k != k_norm:
                    wl_dirty = True
                entry = dict(val) if isinstance(val, dict) else {}
                if k_norm not in folded_wl:
                    folded_wl[k_norm] = entry
                else:
                    wl_dirty = True
                    prev_last = folded_wl[k_norm].get("last")
                    new_last = entry.get("last")
                    prev_num = prev_last if _is_num(prev_last) else float("-inf")
                    new_num = new_last if _is_num(new_last) else float("-inf")
                    if new_num > prev_num or (new_num == prev_num and k == k_norm):
                        folded_wl[k_norm] = entry
            if wl_dirty:
                base["watch_state"] = folded_wl
                dirty = True

    if "cipher_evt" in base:
        raw_ce = base.get("cipher_evt")
        if not isinstance(raw_ce, dict):
            base["cipher_evt"] = {}
            dirty = True
        else:
            folded_ce = {}
            ce_dirty = False
            for k, day in raw_ce.items():
                k_norm = normalize_cipher_evt_key(k)
                if k != k_norm:
                    ce_dirty = True
                if k_norm not in folded_ce:
                    folded_ce[k_norm] = day
                else:
                    ce_dirty = True
                    prev_day = folded_ce[k_norm]
                    if _is_num(day) and (not _is_num(prev_day) or day > prev_day):
                        folded_ce[k_norm] = day
            if ce_dirty:
                base["cipher_evt"] = folded_ce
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
    if os.path.exists(WD_RESET):
        os.unlink(WD_RESET)
        base = {"bssids": {}, "ssid_bss": {}}
        alerts = [{"ts": now(), "sev": "INFO", "rule": "BASELINE", "data": "cleared by operator"}]
        dirty = True
    base, norm_dirty = normalize_base(base)
    if norm_dirty:
        dirty = True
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
        raw_rows = db.execute("select bssid,ssid,mhz,rssi,cipher,last from wifi").fetchall()
        ts = time.time()
        wifi_by_bssid = {}
        for raw_bssid, ssid, mhz, rssi, cipher, last in raw_rows:
            b_norm = normalize_bssid(raw_bssid)
            if not b_norm:
                continue
            prev_row = wifi_by_bssid.get(b_norm)
            if prev_row is None:
                wifi_by_bssid[b_norm] = (b_norm, ssid, mhz, rssi, cipher, last)
            else:
                prev_last = prev_row[5]
                prev_num = prev_last if _is_num(prev_last) else float("-inf")
                new_num = last if _is_num(last) else float("-inf")
                if new_num > prev_num or (new_num == prev_num and raw_bssid == b_norm):
                    wifi_by_bssid[b_norm] = (b_norm, ssid, mhz, rssi, cipher, last)
        rows = list(wifi_by_bssid.values())
        wifi_last = {bssid: last for bssid, _, _, _, _, last in rows}
        # watchlist rule: watched contact reappearing after >=30m gap -> HIGH
        try:
            wk = set(
                normalize_contact_key(r[0])
                for r in db.execute("SELECT key FROM watch")
                if isinstance(r[0], str) and normalize_contact_key(r[0]).startswith("w:")
            )
            wl = base.get("watch_state")
            if not isinstance(wl, dict):
                wl = {}
            for k in wk:
                last_seen = wifi_last.get(k[2:])
                if last_seen is None:
                    continue
                prev = wl.get(k, {}).get("last", 0)
                if prev and (last_seen - prev) > 1800 and (ts - last_seen) < 300:
                    _d = {"ts": now(), "sev": "HIGH", "rule": "WATCHLIST_SEEN",
                          "key": "WATCH:" + k,
                          "data": k + " back after %dm offline" % int((last_seen - prev) / 60)}
                    if fresh("WATCHLIST_SEEN", k):
                        alerts.append(_d)
                        db.execute("INSERT INTO events VALUES(?,?,?,?)",
                                   (ts, "watch", "WATCHLIST_SEEN", k))
                new_entry = {"last": last_seen}
                if wl.get(k) != new_entry:
                    wl[k] = new_entry
                    base["watch_state"] = wl
                    dirty = True
            for k in list(wl):
                if k not in wk:
                    del wl[k]
                    dirty = True
        except Exception:
            pass

        for bssid, ssid, mhz, rssi, cipher, last in rows:
            if bssid not in base["bssids"]:
                base["bssids"][bssid] = {"ssid": ssid, "first": last}
                dirty = True
                # flood control: cap NEW_BSSID alerts, DB event always logged
                n_nb = sum(1 for a in alerts if a.get("rule") == "NEW_BSSID")
                if n_nb < 10:
                    alerts.append({"ts": now(), "sev": "INFO", "rule": "NEW_BSSID",
                                   "data": f"{ssid} {bssid} ch{mhz}"})
                db.execute("insert into events values(?,?,?,?)",
                           (ts, "wifi", "NEW_BSSID", bssid))
            if _is_named_ssid(ssid):
                ssid_map = base["ssid_bss"].get(ssid)
                if not isinstance(ssid_map, dict):
                    ssid_map = {}
                    base["ssid_bss"][ssid] = ssid_map
                    dirty = True
                if last is not None and (ts - last) < EVIL_TWIN_RECENCY_S:
                    for b2, m2 in ssid_map.items():
                        if b2 == bssid or m2 is None or mhz is None or abs(m2 - mhz) > 25:
                            continue
                        b2_last = wifi_last.get(b2)
                        if b2_last is None or (ts - b2_last) >= EVIL_TWIN_RECENCY_S:
                            continue
                        b_lo, b_hi = (bssid, b2) if bssid < b2 else (b2, bssid)
                        key = f"EVIL_TWIN:{ssid}:{b_lo}:{b_hi}"
                        if not any(a.get("key") == key for a in alerts):
                            _d = {"ts": now(), "sev": "HIGH", "rule": "EVIL_TWIN",
                                  "key": key, "data": f"{ssid}: {bssid}@{mhz} vs {b2}@{m2}"}
                            if fresh("EVIL_TWIN", key):
                                alerts.append(_d)
                                db.execute("INSERT INTO events VALUES(?,?,?,?)",
                                           (ts, "watchdog", "EVIL_TWIN", _d["data"]))
                if ssid_map.get(bssid) != mhz:
                    ssid_map[bssid] = mhz
                    dirty = True
            if cipher in ("OPEN", "WPA-PSK", "?") and _is_named_ssid(ssid):
                _day = int(ts // 86400)
                _ce = base.get("cipher_evt")
                if not isinstance(_ce, dict) or _ce.get(bssid + "|" + cipher) != _day:
                    base.setdefault("cipher_evt", {})[bssid + "|" + cipher] = _day
                    dirty = True
                    db.execute("insert into events values(?,?,?,?)",
                               (ts, "watchdog", "CIPHER_" + cipher, f"{ssid} {bssid}"))
        cells = st.get("cells") or []
        if cells:
            for c in cells:
                pci = c.get("pci")
                if pci is None:
                    continue
                tac = c.get("tac")
                key_id = "%s:%s" % (pci, tac if tac is not None else "?")
                if key_id not in base.get("cells", {}):
                    base.setdefault("cells", {})[key_id] = c.get("t", ts)
                    dirty = True
                    alerts.append({"ts": now(), "sev": "INFO", "rule": "NEW_CELL",
                                   "key": "CELL:" + key_id,
                                   "data": "PCI %s TAC %s EARFCN %s" % (
                                       pci, tac or "unknown", c.get("earfcn"))})
                    db.execute("insert into events values(?,?,?,?)",
                               (ts, "watchdog", "NEW_CELL", key_id))
        # --- MIB fingerprint: CELL_RECONFIG / FAKE_STATION (LTE identity layer)
        mob = None
        try:
            with open(MIB_OBS) as f:
                mob = json.load(f)
        except (OSError, ValueError):
            pass
        fp = mob.get("last") if isinstance(mob, dict) else None
        if isinstance(fp, dict) and fp:
            prev = base.get("mib")
            if prev is None:
                base["mib"] = fp
                dirty = True
                alerts.append({"ts": now(), "sev": "INFO", "rule": "MIB_BASELINE",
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
                if fresh("CELL_RECONFIG", _d.get("data", "")):
                    alerts.append(_d)
                db.execute("insert into events values(?,?,?,?)",
                           (ts, "watchdog", "CELL_RECONFIG", json.dumps(fp)))
                base["mib"] = fp
                dirty = True
        # --- paging volume: attach/paging traffic evidence per window
        try:
            with open(PAGING_OBS) as f:
                pob = json.load(f)
            if pob.get("recs", 0) > 0 and base.get("paging_recs") and \
                    pob["recs"] > 5 * base.get("paging_recs", 0):
                alerts.append({"ts": now(), "sev": "INFO", "rule": "PAGING_SPIKE",
                               "key": "PAGING",
                               "data": "paging records %s vs baseline %s" % (
                                   pob["recs"], base.get("paging_recs"))})
            new_paging_recs = pob.get("recs", base.get("paging_recs", 0))
            if "paging_recs" not in base or base.get("paging_recs") != new_paging_recs:
                base["paging_recs"] = new_paging_recs
                dirty = True
        except Exception:
            pass
        db.commit()
    finally:
        db.close()
    # collect unpushed alerts and heartbeat, persist OUT and BASE first, then dispatch HA pushes
    pending_pushes = []
    for a in alerts:
        if "_pushed" not in a:
            a["_pushed"] = ts
            pending_pushes.append((
                "sensor.rfdeck_alert",
                a.get("rule"),
                {"sev": a.get("sev"), "data": a.get("data"),
                 "key": a.get("key", ""), "ts": a.get("ts")},
            ))
    global _hb
    _hb += 1
    if _hb % 6 == 1:
        pending_pushes.append(("sensor.rfdeck_link", "LIVE", {"deck": "tb-x704v", "cycle": ts}))
    alerts = alerts[-200:]
    tmp = OUT + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"ts": now(), "watch": "LIVE", "rules_active":
                   ["NEW_BSSID", "EVIL_TWIN", "OPEN_CIPHER",
                    "LTE:CELLWATCH_ACTIVE" if cells else "LTE:ARMED_NO_SIM"],
                   "alerts": alerts[-50:], "baseline_bssids": len(base["bssids"])}, f)
    os.replace(tmp, OUT)
    if dirty:
        tmp = BASE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(base, f)
        os.replace(tmp, BASE)
    for entity, state, attrs in pending_pushes:
        ha_push(entity, state, attrs)
    return base, alerts, dirty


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
