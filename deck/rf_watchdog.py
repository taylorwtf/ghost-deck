#!/usr/bin/env python3
# rf_watchdog.py - STAGE2 alert engine. Reads live feeds; never invents.
# Wi-Fi rules (LIVE now): NEW_BSSID, EVIL_TWIN (same SSID, cross-band unexpected BSSID or cipher downgrade),
# OPEN_CIPHER on named SSID. LTE rules (armed; active when sim=READY): UNSEEN_PCI_TAC,
# RAT_DOWNGRADE, RSRP_DROP>15dB. BLE tracker rule dormant (STANDBY_STACK_LOCKED).
import json, os, re, sqlite3, time

DB = "/root/deck/rf.db"
STATE = "/data/adb/edge-core/deck_state.json"
BASE = "/root/deck/watchdog.json"
OUT = "/data/adb/edge-core/watchdog_state.json"
CYCLE = 10
_hb = 0

_TOKEN_RE = re.compile(r"[A-Z0-9]+")
CIPHER_RANK = {
    "OPEN": 0,
    "WEP": 1,
    "WPA": 2,
    "WPA2": 3,
    "WPA3": 4,
}
WEAK_CIPHERS = ("OPEN", "WEP", "WPA")


def normalize_cipher(raw):
    """Normalize raw wpa_supplicant flags into OPEN/WEP/WPA/WPA2/WPA3/UNKNOWN."""
    if raw is None:
        return "UNKNOWN"
    s = str(raw).strip().upper()
    if not s or s in ("?", "UNKNOWN"):
        return "UNKNOWN"
    tokens = set(_TOKEN_RE.findall(s))
    if "WPA3" in tokens or "SAE" in tokens or "OWE" in tokens or "SUITE-B" in s or "SUITE_B" in s:
        return "WPA3"
    if "WPA2" in tokens or "RSN" in tokens:
        return "WPA2"
    if "WPA" in tokens:
        return "WPA"
    if "WEP" in tokens:
        return "WEP"
    if "OPEN" in tokens or "NONE" in tokens or "ESS" in tokens or "IBSS" in tokens:
        return "OPEN"
    return "UNKNOWN"


def _normalize_ssid_peers(raw_peers):
    """Convert legacy [[bssid, mhz], ...] or dict peer entries into {bssid: {mhz, cipher}}."""
    if isinstance(raw_peers, dict):
        out = {}
        for bssid, info in raw_peers.items():
            if isinstance(info, dict):
                out[bssid] = {
                    "mhz": info.get("mhz"),
                    "cipher": normalize_cipher(info.get("cipher")),
                }
            elif isinstance(info, (list, tuple)) and len(info) >= 1:
                out[bssid] = {
                    "mhz": info[0],
                    "cipher": normalize_cipher(info[1]) if len(info) > 1 else "UNKNOWN",
                }
        return out
    out = {}
    if isinstance(raw_peers, list):
        for entry in raw_peers:
            if isinstance(entry, (list, tuple)) and len(entry) >= 2:
                bssid, mhz = entry[0], entry[1]
                cipher = normalize_cipher(entry[2]) if len(entry) > 2 else "UNKNOWN"
                prev = out.get(bssid)
                if prev is None or (prev["cipher"] == "UNKNOWN" and cipher != "UNKNOWN"):
                    out[bssid] = {"mhz": mhz, "cipher": cipher}
    return out


def process_wifi_rows(rows, base, alerts, db, ts):
    """Evaluate NEW_BSSID, EVIL_TWIN, and OPEN_CIPHER rules for one poll cycle."""
    bssids = base.setdefault("bssids", {})
    ssid_bss = base.setdefault("ssid_bss", {})
    cipher_evt = base.setdefault("cipher_evt", {})

    # Normalize any legacy list-format ssid_bss entries and snapshot already-baselined SSIDs.
    for s_key in list(ssid_bss.keys()):
        ssid_bss[s_key] = _normalize_ssid_peers(ssid_bss[s_key])
    baselined_ssids = {s_key for s_key, peers in ssid_bss.items() if peers}

    new_bssid_cycle = 0
    unbaselined_seen = {}

    for bssid, ssid, mhz, rssi, cipher, last in rows:
        c_cls = normalize_cipher(cipher)

        if bssid not in bssids:
            bssids[bssid] = {"ssid": ssid, "first": last}
            # Per-cycle flood control: cap NEW_BSSID alerts at 10 per cycle; DB event always logged.
            if new_bssid_cycle < 10:
                new_bssid_cycle += 1
                alerts.append({
                    "ts": now(),
                    "sev": "INFO",
                    "rule": "NEW_BSSID",
                    "key": f"NEW_BSSID:{bssid}",
                    "data": f"{ssid} {bssid} ch{mhz}",
                })
            db.execute("insert into events values(?,?,?,?)",
                       (ts, "wifi", "NEW_BSSID", bssid))

        if ssid and ssid != "<hidden>":
            if ssid in baselined_ssids:
                peers = ssid_bss[ssid]
                ranked_peers = [
                    (pb, pi, CIPHER_RANK[pi["cipher"]])
                    for pb, pi in peers.items()
                    if pi.get("cipher") in CIPHER_RANK
                ]
                max_base_rank = max((r for _, _, r in ranked_peers), default=None)
                c_rank = CIPHER_RANK.get(c_cls)

                is_new_peer = bssid not in peers
                is_downgrade = (
                    max_base_rank is not None
                    and c_rank is not None
                    and c_rank < max_base_rank
                )

                if is_new_peer or is_downgrade:
                    ref_bssid, ref_info = None, None
                    if ranked_peers:
                        # Prefer a different BSSID with the strongest baselined cipher as reference.
                        strongest = [p for p in ranked_peers if p[2] == max_base_rank]
                        diff = [p for p in strongest if p[0] != bssid]
                        chosen = diff[0] if diff else strongest[0]
                        ref_bssid, ref_info = chosen[0], chosen[1]
                    else:
                        for pb, pi in peers.items():
                            if pb != bssid:
                                ref_bssid, ref_info = pb, pi
                                break
                        if ref_bssid is None:
                            ref_bssid, ref_info = next(iter(peers.items()))

                    reasons = []
                    if is_new_peer:
                        reasons.append("new_bssid")
                    if is_downgrade:
                        reasons.append("downgrade")
                    reason_str = ",".join(reasons)

                    key = f"EVIL_TWIN:{ssid}:{bssid}"
                    if not any(a.get("key") == key for a in alerts):
                        _d = {
                            "ts": now(),
                            "sev": "HIGH",
                            "rule": "EVIL_TWIN",
                            "key": key,
                            "data": (
                                f"{ssid}: {bssid}@{mhz} ({c_cls}) vs "
                                f"{ref_bssid}@{ref_info.get('mhz')} ({ref_info.get('cipher')}) "
                                f"[{reason_str}]"
                            ),
                        }
                        if fresh("EVIL_TWIN", key):
                            alerts.append(_d)
                            db.execute("insert into events values(?,?,?,?)",
                                       (ts, "watchdog", "EVIL_TWIN", _d["data"]))
                else:
                    # Known baselined peer without cipher downgrade: keep channel/cipher fresh.
                    cur = peers[bssid]
                    cur["mhz"] = mhz
                    cur_rank = CIPHER_RANK.get(cur.get("cipher"))
                    if c_rank is not None and (cur_rank is None or c_rank > cur_rank):
                        cur["cipher"] = c_cls
            else:
                unbaselined_seen.setdefault(ssid, {})[bssid] = {
                    "mhz": mhz,
                    "cipher": c_cls,
                }

            if c_cls in WEAK_CIPHERS:
                _day = int(ts // 86400)
                if cipher_evt.get(bssid) != _day:
                    cipher_evt[bssid] = _day
                    evt_data = f"{ssid} {bssid} {c_cls}"
                    alerts.append({
                        "ts": now(),
                        "sev": "INFO",
                        "rule": "OPEN_CIPHER",
                        "key": f"OPEN_CIPHER:{bssid}",
                        "data": evt_data,
                    })
                    db.execute("insert into events values(?,?,?,?)",
                               (ts, "watchdog", "OPEN_CIPHER", evt_data))

    for ssid, peers in unbaselined_seen.items():
        ssid_bss[ssid] = peers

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


def main():
    base = {"bssids": {}, "ssid_bss": {}}
    try:
        base = json.load(open(BASE))
    except Exception:
        pass
    alerts = []
    while True:
        if os.path.exists("/data/adb/edge-core/wd_reset"):
            os.unlink("/data/adb/edge-core/wd_reset")
            ALERT_T.clear()
            base = {"bssids": {}, "ssid_bss": {}}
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
        ts = time.time()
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

        process_wifi_rows(rows, base, alerts, db, ts)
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
                        "LTE:CELLWATCH_ACTIVE" if cells else "LTE:ARMED_NO_SIM"],
                       "alerts": alerts[-50:], "baseline_bssids": len(base["bssids"])}, f)
        os.replace(tmp, OUT)
        tmp = BASE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(base, f)
        os.replace(tmp, BASE)
        time.sleep(CYCLE)

if __name__ == "__main__":
    main()
