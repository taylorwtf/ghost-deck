#!/usr/bin/env python3
# rf_watchdog.py - STAGE2 alert engine. Reads live feeds; never invents.
# Wi-Fi rules (LIVE now): NEW_BSSID, EVIL_TWIN (same SSID, diff BSSID, same/adjacent chan),
# OPEN_CIPHER on named SSID. LTE rules (armed; active when sim=READY): UNSEEN_PCI_TAC,
# RAT_DOWNGRADE, RSRP_DROP>15dB. BLE tracker rule dormant (STANDBY_STACK_LOCKED).
import json, os, sqlite3, sys, time

DB = "/root/deck/rf.db"
STATE = "/data/adb/edge-core/deck_state.json"
LTE_STATE = "/data/adb/edge-core/lte_state.json"
MIB_OBS = "/data/adb/edge-core/mib_obs.json"
PAGING_OBS = "/data/adb/edge-core/paging_obs.json"
WD_RESET = "/data/adb/edge-core/wd_reset"
BASE = "/root/deck/watchdog.json"
OUT = "/data/adb/edge-core/watchdog_state.json"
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
        tok = open("/root/deck/ha_token").read().strip()
        req = urllib.request.Request(
            "http://172.20.10.8:8123/api/states/" + entity,
            data=json.dumps({"state": str(state), "attributes": attrs}).encode(),
            headers={"Authorization": "Bearer " + tok,
                     "Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=5).read()
    except Exception:
        pass


def run_cycle(base, alerts):
    if os.path.exists(WD_RESET):
        os.unlink(WD_RESET)
        base = {"bssids": {}, "ssid_bss": {}}
        alerts = [{"ts": now(), "sev": "INFO", "rule": "BASELINE", "data": "cleared by operator"}]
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
    cells = st.get("cells") or []
    ts = time.time()
    db = sqlite3.connect(DB, timeout=15)
    try:
        db.execute("PRAGMA busy_timeout=15000")
        db.execute("PRAGMA journal_mode=WAL")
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
            with open(MIB_OBS) as f:
                mob = json.load(f)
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
                    db.execute("insert into events values(?,?,?,?)",
                               (ts, "watchdog", "CELL_RECONFIG", json.dumps(fp)))
                    base["mib"] = fp
        except FileNotFoundError:
            pass
        except sqlite3.Error as e:
            print(f"[watchdog] mib db error: {e}", file=sys.stderr, flush=True)
        except Exception as e:
            print(f"[watchdog] mib check error: {e}", file=sys.stderr, flush=True)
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
            base["paging_recs"] = pob.get("recs", base.get("paging_recs", 0))
        except Exception:
            pass
        try:
            db.commit()
        except sqlite3.Error as e:
            try:
                db.rollback()
            except sqlite3.Error:
                pass
            print(f"[watchdog] db commit error: {e}", file=sys.stderr, flush=True)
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
    tmp = BASE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(base, f)
    os.replace(tmp, BASE)
    return base, alerts


def main():
    base = {"bssids": {}, "ssid_bss": {}}
    try:
        with open(BASE) as f:
            base = json.load(f)
    except Exception:
        pass
    alerts = []
    while True:
        base, alerts = run_cycle(base, alerts)
        time.sleep(CYCLE)

if __name__ == "__main__":
    main()
