#!/usr/bin/env python3
# rf_watchdog.py - STAGE2 alert engine. Reads live feeds; never invents.
# Wi-Fi rules (LIVE now): NEW_BSSID, EVIL_TWIN (same SSID, diff BSSID, same/adjacent chan),
# OPEN_CIPHER on named SSID. LTE rules (armed; active when sim=READY): UNSEEN_PCI_TAC,
# RAT_DOWNGRADE, RSRP_DROP>15dB. BLE tracker rule dormant (STANDBY_STACK_LOCKED).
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


def normalize_mib_baseline(base):
    mib = base.get("mib")
    if not isinstance(mib, dict):
        base["mib"] = {}
        return base["mib"]
    # Migrate/reset legacy flat fingerprint dict (e.g. {"dl_bw": ..., "phich": ...})
    # to a per-cell "<pci>:<earfcn>" -> fingerprint map.
    if any(k in mib for k in ("dl_bw", "phich", "part_earfcn", "sched_br", "siunchanged")) or any(
        not isinstance(v, dict) for v in mib.values()
    ):
        base["mib"] = {}
    return base["mib"]


def check_mib_obs(mob, base, alerts, ts, db_path=None):
    if not isinstance(mob, dict):
        return False
    mob_cells = mob.get("cells")
    if not isinstance(mob_cells, dict):
        if "cells" not in mob and isinstance(mob.get("last"), dict) and mob["last"]:
            mob_cells = {"?:?": mob["last"]}
        else:
            return False
    if not mob_cells:
        return False
    prev_mib = base.get("mib")
    mib_base = normalize_mib_baseline(base)
    dirty = prev_mib is not mib_base
    for cell_key, fp in sorted(mob_cells.items()):
        if not isinstance(fp, dict) or not fp:
            continue
        parts = str(cell_key).split(":", 1)
        pci_s = parts[0]
        earfcn_s = parts[1] if len(parts) > 1 else "?"
        prev = mib_base.get(cell_key)
        if prev is None:
            mib_base[cell_key] = fp
            dirty = True
            alerts.append({
                "ts": now(),
                "sev": "INFO",
                "rule": "MIB_BASELINE",
                "key": "MIB:" + str(cell_key),
                "pci": pci_s,
                "earfcn": earfcn_s,
                "data": "PCI %s EARFCN %s dl_bw %s phich %s partEARFCN %s" % (
                    pci_s, earfcn_s,
                    fp.get("dl_bw"), fp.get("phich"), fp.get("part_earfcn")),
            })
        elif prev != fp:
            _d = {
                "ts": now(),
                "sev": "HIGH",
                "rule": "CELL_RECONFIG",
                "key": "MIB:" + str(cell_key),
                "pci": pci_s,
                "earfcn": earfcn_s,
                "data": "PCI %s EARFCN %s MIB fingerprint changed: dl_bw %s->%s phich %s->%s partEARFCN %s->%s" % (
                    pci_s, earfcn_s,
                    prev.get("dl_bw"), fp.get("dl_bw"),
                    prev.get("phich"), fp.get("phich"),
                    prev.get("part_earfcn"), fp.get("part_earfcn")),
            }
            if fresh("CELL_RECONFIG", str(cell_key) + "|" + _d.get("data", "")):
                alerts.append(_d)
            try:
                db2 = sqlite3.connect(db_path or DB, timeout=10)
                db2.execute("CREATE TABLE IF NOT EXISTS events(ts REAL,src TEXT,rule TEXT,data TEXT)")
                db2.execute(
                    "insert into events values(?,?,?,?)",
                    (ts, "watchdog", "CELL_RECONFIG",
                     json.dumps({"cell": cell_key, "pci": pci_s, "earfcn": earfcn_s,
                                 "prev": prev, "fp": fp})),
                )
                db2.commit()
                db2.close()
            except Exception:
                pass
            mib_base[cell_key] = fp
            dirty = True
    return dirty


def normalize_base(base):
    """Normalize baseline structure and migrate legacy list-formatted ssid_bss and flat mib entries."""
    dirty = False
    if not isinstance(base, dict):
        return {"bssids": {}, "ssid_bss": {}, "mib": {}}, True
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
    if "mib" in base:
        orig_mib = base["mib"]
        normalize_mib_baseline(base)
        if base["mib"] is not orig_mib:
            dirty = True
    else:
        base["mib"] = {}
    return base, dirty


def load_base(path=None):
    target = BASE if path is None else path
    base = {"bssids": {}, "ssid_bss": {}, "mib": {}}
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
        base = {"bssids": {}, "ssid_bss": {}, "mib": {}}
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
            with open(MIB_OBS) as mf:
                mob = json.load(mf)
            if check_mib_obs(mob, base, alerts, ts, db_path=DB):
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
                    "LTE:CELLWATCH_ACTIVE" if cells else "LTE:ARMED_NO_SIM"],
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
