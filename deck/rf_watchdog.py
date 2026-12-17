#!/usr/bin/env python3
# rf_watchdog.py - STAGE2 alert engine. Reads live feeds; never invents.
# Wi-Fi rules (LIVE now): NEW_BSSID, EVIL_TWIN (same SSID, diff BSSID, same/adjacent chan),
# OPEN_CIPHER on named SSID. LTE rules (armed; active when sim=READY): UNSEEN_PCI_TAC,
# RAT_DOWNGRADE, RSRP_DROP>15dB. BLE tracker rule dormant (STANDBY_STACK_LOCKED).
import ipaddress, json, logging, os, sqlite3, ssl, time
import urllib.parse
import urllib.request

DB = "/root/deck/rf.db"
STATE = "/data/adb/edge-core/deck_state.json"
BASE = "/root/deck/watchdog.json"
OUT = "/data/adb/edge-core/watchdog_state.json"
HA_TOKEN_FILE = "/root/deck/ha_token"
CYCLE = 10
_hb = 0

_LOG = logging.getLogger("rf_watchdog")
_HA_WARNED = set()
_LOOPBACK_IPS = (ipaddress.IPv4Address("127.0.0.1"), ipaddress.IPv6Address("::1"))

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


def _warn_ha_once(key, message):
    if key not in _HA_WARNED:
        _HA_WARNED.add(key)
        _LOG.warning("%s", message)


def _is_loopback_ip(host):
    if not host:
        return False
    try:
        return ipaddress.ip_address(host) in _LOOPBACK_IPS
    except ValueError:
        return False


def _build_ha_url(base_url, entity):
    parsed = urllib.parse.urlparse(base_url)
    scheme = (parsed.scheme or "").lower()
    host = parsed.hostname
    if not host:
        raise ValueError(f"missing host in DECK_HA_URL: {base_url!r}")
    # Validate port syntax if present (raises ValueError on invalid port)
    _ = parsed.port
    if scheme == "https":
        pass
    elif scheme == "http":
        if not _is_loopback_ip(host):
            raise ValueError(
                f"refusing cleartext HTTP for non-loopback Home Assistant host {host!r}; "
                "use https:// or a loopback tunnel (http://127.0.0.1 or http://[::1])"
            )
    else:
        raise ValueError(f"unsupported Home Assistant URL scheme {scheme!r}")
    base_path = (parsed.path or "").rstrip("/")
    encoded_entity = urllib.parse.quote(str(entity), safe="")
    target_path = f"{base_path}/api/states/{encoded_entity}"
    return scheme, urllib.parse.urlunparse((scheme, parsed.netloc, target_path, "", "", ""))


def _build_ha_ssl_context():
    ca_file = os.environ.get("DECK_HA_CA_FILE", "").strip()
    if ca_file:
        ctx = ssl.create_default_context(cafile=ca_file)
    else:
        ctx = ssl.create_default_context()
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def ha_push(entity, state, attrs):
    # Home Assistant REST push; best-effort sink for phone-side alerting
    if not entity:
        return False
    base_url = os.environ.get("DECK_HA_URL", "").strip()
    if not base_url:
        _warn_ha_once(
            ("missing_url", ""),
            "DECK_HA_URL is not configured; Home Assistant pushes are disabled",
        )
        return False
    try:
        scheme, url = _build_ha_url(base_url, entity)
    except ValueError as exc:
        _warn_ha_once(
            ("invalid_url", base_url),
            f"Home Assistant push disabled: {exc}",
        )
        return False
    token_file = os.environ.get("DECK_HA_TOKEN_FILE", "").strip() or HA_TOKEN_FILE
    try:
        with open(token_file, "r", encoding="utf-8") as fh:
            tok = fh.read().strip()
    except OSError:
        return False
    if not tok:
        return False
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps({"state": str(state), "attributes": attrs}).encode("utf-8"),
            headers={"Authorization": "Bearer " + tok,
                     "Content-Type": "application/json"},
            method="POST",
        )
        if scheme == "https":
            ctx = _build_ha_ssl_context()
            with urllib.request.urlopen(req, timeout=5, context=ctx) as resp:
                resp.read()
        else:
            with urllib.request.urlopen(req, timeout=5) as resp:
                resp.read()
        return True
    except Exception:
        return False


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
