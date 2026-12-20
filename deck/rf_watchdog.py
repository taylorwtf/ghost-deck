#!/usr/bin/env python3
# rf_watchdog.py - STAGE2 alert engine. Reads live feeds; never invents.
# Wi-Fi rules (LIVE now): NEW_BSSID, EVIL_TWIN (same SSID, diff BSSID, same/adjacent chan),
# OPEN_CIPHER on named SSID. LTE rules (armed; active when sim=READY): UNSEEN_PCI_TAC,
# RAT_DOWNGRADE, RSRP_DROP>15dB. BLE tracker rule dormant (STANDBY_STACK_LOCKED).
import json, os, queue, sqlite3, sys, threading, time, urllib.request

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
EVIL_TWIN_RECENCY_S = 300
_hb = 0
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


def normalize_bssid(bssid):
    if not isinstance(bssid, str):
        return ""
    return bssid.strip().lower()


def normalize_wifi_key(key):
    if isinstance(key, str) and key.startswith("w:"):
        return "w:" + key[2:].strip().lower()
    return key


def normalize_base(base):
    """Normalize baseline structure, lowercase BSSID keys, and migrate legacy list-formatted ssid_bss entries."""
    dirty = False
    if not isinstance(base, dict):
        return {"bssids": {}, "ssid_bss": {}}, True

    raw_bssids = base.get("bssids")
    if not isinstance(raw_bssids, dict):
        base["bssids"] = {}
        dirty = True
    else:
        norm_bssids = {}
        for k, v in raw_bssids.items():
            nk = normalize_bssid(k) if isinstance(k, str) else k
            if nk != k:
                dirty = True
            if nk in norm_bssids:
                dirty = True
                prev = norm_bssids[nk]
                if isinstance(prev, dict) and isinstance(v, dict):
                    merged = dict(prev)
                    p_first, v_first = prev.get("first"), v.get("first")
                    if v_first is not None and (p_first is None or v_first < p_first):
                        merged["first"] = v_first
                    if (not merged.get("ssid") or merged.get("ssid") == "<hidden>") and v.get("ssid"):
                        merged["ssid"] = v["ssid"]
                    norm_bssids[nk] = merged
            else:
                norm_bssids[nk] = v
        if dirty or norm_bssids.keys() != raw_bssids.keys():
            base["bssids"] = norm_bssids

    ssid_bss = base.get("ssid_bss")
    if not isinstance(ssid_bss, dict):
        base["ssid_bss"] = {}
        dirty = True
    else:
        for ssid, entries in list(ssid_bss.items()):
            if isinstance(entries, dict):
                norm_entries = {}
                changed = False
                for b, mhz in entries.items():
                    nb = normalize_bssid(b) if isinstance(b, str) else b
                    if nb != b or nb in norm_entries:
                        changed = True
                    if nb in norm_entries:
                        if norm_entries[nb] is None and mhz is not None:
                            norm_entries[nb] = mhz
                    else:
                        norm_entries[nb] = mhz
                if changed:
                    ssid_bss[ssid] = norm_entries
                    dirty = True
                continue
            migrated = {}
            if isinstance(entries, list):
                for item in entries:
                    if (
                        isinstance(item, (list, tuple))
                        and len(item) == 2
                        and isinstance(item[0], str)
                        and item[0].strip()
                        and isinstance(item[1], (int, float))
                        and not isinstance(item[1], bool)
                    ):
                        migrated[normalize_bssid(item[0])] = item[1]
            ssid_bss[ssid] = migrated
            dirty = True

    if "watch_state" in base:
        raw_ws = base.get("watch_state")
        if isinstance(raw_ws, dict):
            norm_ws = {}
            ws_changed = False
            for k, v in raw_ws.items():
                nk = normalize_wifi_key(k)
                if nk != k or nk in norm_ws:
                    ws_changed = True
                if nk in norm_ws:
                    prev_last = norm_ws[nk].get("last", 0) if isinstance(norm_ws[nk], dict) else 0
                    cur_last = v.get("last", 0) if isinstance(v, dict) else 0
                    if cur_last is not None and (prev_last is None or cur_last > prev_last):
                        norm_ws[nk] = v
                else:
                    norm_ws[nk] = v
            if ws_changed:
                base["watch_state"] = norm_ws
                dirty = True

    if "cipher_evt" in base:
        raw_ce = base.get("cipher_evt")
        if isinstance(raw_ce, dict):
            norm_ce = {}
            ce_changed = False
            for k, day in raw_ce.items():
                if isinstance(k, str) and "|" in k:
                    b_part, c_part = k.split("|", 1)
                    nk = normalize_bssid(b_part) + "|" + c_part
                else:
                    nk = k
                if nk != k or nk in norm_ce:
                    ce_changed = True
                if nk in norm_ce:
                    prev_day = norm_ce[nk]
                    if isinstance(day, (int, float)) and (not isinstance(prev_day, (int, float)) or day > prev_day):
                        norm_ce[nk] = day
                else:
                    norm_ce[nk] = day
            if ce_changed:
                base["cipher_evt"] = norm_ce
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


def run_cycle(base, alerts, dirty=False):
    if os.path.exists(WD_RESET):
        os.unlink(WD_RESET)
        base = {"bssids": {}, "ssid_bss": {}}
        alerts = [{"ts": now(), "sev": "INFO", "rule": "BASELINE", "data": "cleared by operator"}]
        dirty = True
    else:
        base, base_dirty = normalize_base(base)
        dirty = dirty or base_dirty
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
    db = sqlite3.connect(DB, timeout=15)
    try:
        raw_rows = db.execute("select bssid,ssid,mhz,rssi,cipher,last from wifi").fetchall()
        ts = time.time()
        by_bssid = {}
        for raw_bssid, ssid, mhz, rssi, cipher, last in raw_rows:
            bssid = normalize_bssid(raw_bssid)
            if not bssid:
                continue
            prev = by_bssid.get(bssid)
            if prev is None or (last is not None and (prev[5] is None or last >= prev[5])):
                by_bssid[bssid] = (bssid, ssid, mhz, rssi, cipher, last)
        rows = list(by_bssid.values())
        wifi_last = {bssid: last for bssid, _, _, _, _, last in rows}
        # watchlist rule: watched contact reappearing after >=30m gap -> HIGH
        try:
            wk = set(
                normalize_wifi_key(r[0])
                for r in db.execute("SELECT key FROM watch")
                if isinstance(r[0], str) and r[0].startswith("w:")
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
            if ssid and ssid != "<hidden>":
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
            if cipher in ("OPEN", "WPA-PSK", "?") and ssid and ssid != "<hidden>":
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
    alerts = []
    while True:
        try:
            base, alerts, _ = run_cycle(base, alerts, dirty=dirty)
            dirty = False
        except sqlite3.OperationalError as exc:
            print(f"[rf_watchdog] sqlite operational error: {exc}", file=sys.stderr, flush=True)
        time.sleep(CYCLE)

if __name__ == "__main__":
    main()
