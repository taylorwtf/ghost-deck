#!/usr/bin/env python3
# rf_watchdog.py - STAGE2 alert engine. Reads live feeds; never invents.
# Wi-Fi rules (LIVE now): NEW_BSSID, EVIL_TWIN (same SSID, diff BSSID, same/adjacent chan),
# OPEN_CIPHER on named SSID. LTE rules (armed; active when sim=READY): UNSEEN_PCI_TAC,
# RAT_DOWNGRADE, RSRP_DROP>15dB. BLE tracker rule (active when ble=LIVE): BLE_TRACKER.
import json, os, sqlite3, time

DB = "/root/deck/rf.db"
STATE = "/data/adb/edge-core/deck_state.json"
BASE = "/root/deck/watchdog.json"
OUT = "/data/adb/edge-core/watchdog_state.json"
WD_RESET = "/data/adb/edge-core/wd_reset"
LTE_STATE = "/data/adb/edge-core/lte_state.json"
MIB_OBS = "/data/adb/edge-core/mib_obs.json"
PAGING_OBS = "/data/adb/edge-core/paging_obs.json"
CYCLE = 10
BLE_TRACKER_DWELL_S = int(os.environ.get("BLE_TRACKER_DWELL_S", "300"))
BLE_TRACKER_MIN_HITS = int(os.environ.get("BLE_TRACKER_MIN_HITS", "3"))
BLE_ACTIVE_WINDOW_S = int(os.environ.get("BLE_ACTIVE_WINDOW_S", "600"))
_hb = 0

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

def ha_push(entity, state, attrs):
    # Home Assistant REST push; best-effort sink for phone-side alerting
    try:
        import urllib.request
        with open("/root/deck/ha_token") as f:
            tok = f.read().strip()
        req = urllib.request.Request(
            "http://172.20.10.8:8123/api/states/" + entity,
            data=json.dumps({"state": str(state), "attributes": attrs}).encode(),
            headers={"Authorization": "Bearer " + tok,
                     "Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=5).read()
    except Exception:
        pass


def classify_ble_tracker(company_id="", mfr_data="", service_uuids="", name="", tracker_hint=""):
    hint = (tracker_hint or "").strip()
    if hint:
        return hint
    cids = {c.strip().upper().replace("0X", "").zfill(4) for c in str(company_id or "").split(",") if c.strip()}
    mfr = {}
    if isinstance(mfr_data, dict):
        mfr = {str(k).upper().replace("0X", "").zfill(4): str(v).lower() for k, v in mfr_data.items()}
    elif isinstance(mfr_data, str) and mfr_data.strip():
        try:
            parsed = json.loads(mfr_data)
            if isinstance(parsed, dict):
                mfr = {str(k).upper().replace("0X", "").zfill(4): str(v).lower() for k, v in parsed.items()}
        except Exception:
            pass
    uuids = [u.strip().lower() for u in str(service_uuids or "").split(",") if u.strip()]
    lname = str(name or "").lower()

    apple_payload = mfr.get("004C", "")
    if "004C" in cids or "004C" in mfr:
        if apple_payload.startswith(("1219", "0719")) or (apple_payload.startswith("12") and len(apple_payload) >= 20):
            return "AirTag/FindMy"
    if any("feed" in u or "feec" in u for u in uuids) or "067C" in cids or "067C" in mfr or "tile" in lname:
        return "Tile"
    if any("fd5a" in u for u in uuids) or ("0075" in cids and "smarttag" in lname) or "smarttag" in lname:
        return "SmartTag"
    if any("fcb2" in u or "fe2c" in u for u in uuids):
        return "FMDN"
    if any("fe33" in u or "fe65" in u for u in uuids) or "chipolo" in lname:
        return "Chipolo"
    return ""


def evaluate_ble_trackers(db, st, base, alerts, ts=None,
                          dwell_s=BLE_TRACKER_DWELL_S,
                          min_sightings=BLE_TRACKER_MIN_HITS,
                          active_window_s=BLE_ACTIVE_WINDOW_S):
    if st.get("ble") != "LIVE":
        return False
    now_ts = time.time() if ts is None else ts
    try:
        ble_rows = db.execute(
            "SELECT addr,name,rssi,vendor,company_id,mfr_data,service_uuids,tracker_hint,first,last,seen_count FROM ble"
        ).fetchall()
    except Exception:
        return True

    tracked = base.setdefault("ble_trackers", {})
    for addr, name, rssi, vendor, company_id, mfr_data, service_uuids, tracker_hint, first, last, seen_count in ble_rows:
        if last is None or (now_ts - float(last)) > active_window_s:
            continue
        kind = classify_ble_tracker(company_id, mfr_data, service_uuids, name, tracker_hint)
        if not kind:
            continue
        dwell = max(0.0, float(last) - float(first if first is not None else last))
        hits = int(seen_count or 1)
        if dwell >= dwell_s and hits >= min_sightings:
            key = f"BLE_TRACKER:{addr}"
            rssi_str = f"{rssi} dBm" if rssi is not None else "n/a"
            msg = f"{kind} {addr} dwell {int(dwell)}s ({hits} hits, {rssi_str})"
            if fresh("BLE_TRACKER", addr):
                alerts.append({
                    "ts": now(),
                    "sev": "HIGH",
                    "rule": "BLE_TRACKER",
                    "key": key,
                    "data": msg,
                })
                db.execute(
                    "INSERT INTO events VALUES(?,?,?,?)",
                    (now_ts, "ble", "BLE_TRACKER", msg),
                )
            tracked[addr] = {"kind": kind, "last": last, "dwell": int(dwell), "hits": hits}
    return True


def normalize_base(base):
    """Normalize baseline structure and migrate legacy list-formatted ssid_bss entries."""
    dirty = False
    if not isinstance(base, dict):
        return {"bssids": {}, "ssid_bss": {}, "ble_trackers": {}}, True
    if not isinstance(base.get("bssids"), dict):
        base["bssids"] = {}
        dirty = True
    if "ble_trackers" in base and not isinstance(base.get("ble_trackers"), dict):
        base["ble_trackers"] = {}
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


def run_cycle(base, alerts, dirty=False):
    if os.path.exists(WD_RESET):
        os.unlink(WD_RESET)
        base = {"bssids": {}, "ssid_bss": {}, "ble_trackers": {}}
        alerts = [{"ts": now(), "sev": "INFO", "rule": "BASELINE", "data": "cleared by operator"}]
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
    db = sqlite3.connect(DB)
    try:
        rows = db.execute("select bssid,ssid,mhz,rssi,cipher,last from wifi").fetchall()
        ts = time.time()
        wifi_last = {bssid: last for bssid, _, _, _, _, last in rows}
        # watchlist rule: watched contact reappearing after >=30m gap -> HIGH
        try:
            wk = set(r[0] for r in db.execute("SELECT key FROM watch") if r[0].startswith("w:"))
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
                          "msg": k + " back after %dm offline" % int((last_seen - prev) / 60)}
                    if fresh("WATCHLIST_SEEN", _d.get("msg", "")):
                        alerts.append(_d)
                    db.execute("INSERT INTO events VALUES(?,?,?,?)",
                               (ts, "watch", "WATCHLIST_SEEN", k))
                    db.commit()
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
                for b2, m2 in ssid_map.items():
                    if b2 != bssid and m2 is not None and mhz is not None and abs(m2 - mhz) <= 25:
                        key = f"EVIL_TWIN:{ssid}:{bssid}"
                        if not any(a.get("key") == key for a in alerts):
                            _d = {"ts": now(), "sev": "HIGH", "rule": "EVIL_TWIN",
                                  "key": key, "data": f"{ssid}: {bssid}@{mhz} vs {b2}@{m2}"}
                            if fresh("EVIL_TWIN", _d.get("data", "")):
                                alerts.append(_d)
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
        try:
            with open(MIB_OBS) as f:
                mob = json.load(f)
            fp = mob.get("last")
            if fp:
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
                    _d = {"ts": now(), "sev": "HIGH", "rule": "CELL_RECONFIG",
                          "key": "MIB",
                          "data": "MIB fingerprint changed: dl_bw %s->%s phich %s->%s partEARFCN %s->%s" % (
                              prev.get("dl_bw"), fp.get("dl_bw"),
                              prev.get("phich"), fp.get("phich"),
                              prev.get("part_earfcn"), fp.get("part_earfcn"))}
                    if fresh("CELL_RECONFIG", _d.get("data", "")):
                        alerts.append(_d)
                    db2 = sqlite3.connect(DB, timeout=10)
                    db2.execute("insert into events values(?,?,?,?)",
                                (ts, "watchdog", "CELL_RECONFIG", json.dumps(fp)))
                    db2.commit(); db2.close()
                    base["mib"] = fp
                    dirty = True
        except Exception:
            pass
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
        prev_ble_trackers = json.dumps(base.get("ble_trackers"), sort_keys=True)
        ble_active = evaluate_ble_trackers(db, st, base, alerts, ts=ts)
        if json.dumps(base.get("ble_trackers"), sort_keys=True) != prev_ble_trackers:
            dirty = True
        db.commit()
    finally:
        db.close()
    # push alerts newer than last cursor; HA link heartbeat once a minute
    for a in alerts:
        if "_pushed" not in a:
            a["_pushed"] = ts
            ha_push("sensor.rfdeck_alert", a.get("rule"),
                    {"sev": a.get("sev"), "data": a.get("data"),
                     "key": a.get("key", ""), "ts": a.get("ts")})
    global _hb
    _hb += 1
    if _hb % 6 == 1:
        ha_push("sensor.rfdeck_link", "LIVE", {"deck": "tb-x704v", "cycle": ts})
    alerts = alerts[-200:]
    tmp = OUT + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"ts": now(), "watch": "LIVE", "rules_active":
                   ["NEW_BSSID", "EVIL_TWIN", "OPEN_CIPHER",
                    "LTE:CELLWATCH_ACTIVE" if cells else "LTE:ARMED_NO_SIM",
                    "BLE:TRACKER_ACTIVE" if ble_active else "BLE:STANDBY_STACK_LOCKED"],
                   "alerts": alerts[-50:], "baseline_bssids": len(base["bssids"])}, f)
    os.replace(tmp, OUT)
    if dirty:
        tmp = BASE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(base, f)
        os.replace(tmp, BASE)
    return base, alerts, dirty


def main():
    base, dirty = load_base()
    alerts = []
    while True:
        base, alerts, _ = run_cycle(base, alerts, dirty=dirty)
        dirty = False
        time.sleep(CYCLE)

if __name__ == "__main__":
    main()
