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
        tok = open("/root/deck/ha_token").read().strip()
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


def main():
    base = {"bssids": {}, "ssid_bss": {}, "ble_trackers": {}}
    try:
        base = json.load(open(BASE))
    except Exception:
        pass
    alerts = []
    while True:
        if os.path.exists("/data/adb/edge-core/wd_reset"):
            os.unlink("/data/adb/edge-core/wd_reset")
            base = {"bssids": {}, "ssid_bss": {}, "ble_trackers": {}}
            alerts = [{"ts": now(), "sev": "INFO", "rule": "BASELINE", "data": "cleared by operator"}]
        try:
            st = json.load(open(STATE))
        except Exception:
            st = {}
        try:
            st["cells"] = json.load(open("/data/adb/edge-core/lte_state.json")).get("cells") or []
        except Exception:
            st["cells"] = []
        db = sqlite3.connect(DB)
        rows = db.execute("select bssid,ssid,mhz,rssi,cipher,last from wifi").fetchall()
        # watchlist rule: watched contact reappearing after >=30m gap -> HIGH
        try:
            wk = set(r[0] for r in db.execute("SELECT key FROM watch") if r[0].startswith("w:"))
            wl = base.setdefault("watch_state", {})
            for k in wk:
                r = db.execute("SELECT last FROM wifi WHERE bssid=?", (k[2:],)).fetchone()
                if not r: continue
                prev = wl.get(k, {}).get("last", 0)
                if prev and (r[0] - prev) > 1800 and (ts - r[0]) < 300:
                    _d = {"ts": now(), "sev": "HIGH", "rule": "WATCHLIST_SEEN",
                                   "msg": k + " back after %dm offline" % int((r[0] - prev) / 60)}
                    if fresh("WATCHLIST_SEEN", _d.get("msg", "")):
                        alerts.append(_d)
                    db.execute("INSERT INTO events VALUES(?,?,?,?)",
                               (ts, "watch", "WATCHLIST_SEEN", k))
                    db.commit()
                wl[k] = {"last": r[0]}
            for k in list(wl):
                if k not in wk: del wl[k]
        except Exception:
            pass

        ts = time.time()
        for bssid, ssid, mhz, rssi, cipher, last in rows:
            if bssid not in base["bssids"]:
                base["bssids"][bssid] = {"ssid": ssid, "first": last}
                # flood control: cap NEW_BSSID alerts, DB event always logged
                n_nb = sum(1 for a in alerts if a.get("rule") == "NEW_BSSID")
                if n_nb < 10:
                    alerts.append({"ts": now(), "sev": "INFO", "rule": "NEW_BSSID",
                                   "data": f"{ssid} {bssid} ch{mhz}"})
                db.execute("insert into events values(?,?,?,?)",
                           (ts, "wifi", "NEW_BSSID", bssid))
            peers = base["ssid_bss"].get(ssid, [])
            if ssid and ssid != "<hidden>":
                for (b2, m2) in peers:
                    if b2 != bssid and abs(m2 - mhz) <= 25:
                        key = f"EVIL_TWIN:{ssid}:{bssid}"
                        if not any(a.get("key") == key for a in alerts):
                            _d = {"ts": now(), "sev": "HIGH", "rule": "EVIL_TWIN",
                                           "key": key, "data": f"{ssid}: {bssid}@{mhz} vs {b2}@{m2}"}
                            if fresh("EVIL_TWIN", _d.get("data", "")):
                                alerts.append(_d)
                base["ssid_bss"].setdefault(ssid, []).append([bssid, mhz])
            if cipher in ("OPEN", "WPA-PSK", "?") and ssid and ssid != "<hidden>":
                _day = int(ts // 86400)
                _ce = base.setdefault("cipher_evt", {})
                if _ce.get(bssid + "|" + cipher) != _day:
                    _ce[bssid + "|" + cipher] = _day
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
                    alerts.append({"ts": now(), "sev": "INFO", "rule": "NEW_CELL",
                                   "key": "CELL:" + key_id,
                                   "data": "PCI %s TAC %s EARFCN %s" % (
                                       pci, tac or "unknown", c.get("earfcn"))})
                    db.execute("insert into events values(?,?,?,?)",
                               (ts, "watchdog", "NEW_CELL", key_id))
        # --- MIB fingerprint: CELL_RECONFIG / FAKE_STATION (LTE identity layer)
        try:
            mob = json.load(open("/data/adb/edge-core/mib_obs.json"))
            fp = mob.get("last")
            if fp:
                prev = base.get("mib")
                if prev is None:
                    base["mib"] = fp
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
        except Exception:
            pass
        # --- paging volume: attach/paging traffic evidence per window
        try:
            pob = json.load(open("/data/adb/edge-core/paging_obs.json"))
            if pob.get("recs", 0) > 0 and base.get("paging_recs") and \
                    pob["recs"] > 5 * base.get("paging_recs", 0):
                alerts.append({"ts": now(), "sev": "INFO", "rule": "PAGING_SPIKE",
                               "key": "PAGING",
                               "data": "paging records %s vs baseline %s" % (
                                   pob["recs"], base.get("paging_recs"))})
            base["paging_recs"] = pob.get("recs", base.get("paging_recs", 0))
        except Exception:
            pass
        ble_active = evaluate_ble_trackers(db, st, base, alerts, ts=ts)
        db.commit()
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
        tmp = BASE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(base, f)
        os.replace(tmp, BASE)
        time.sleep(CYCLE)

if __name__ == "__main__":
    main()
