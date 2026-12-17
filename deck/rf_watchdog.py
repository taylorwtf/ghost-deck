#!/usr/bin/env python3
# rf_watchdog.py - STAGE2 alert engine. Reads live feeds; never invents.
# Wi-Fi rules (LIVE): NEW_BSSID, EVIL_TWIN, OPEN_CIPHER (named SSID, OPEN/WPA-PSK),
# WATCHLIST_SEEN. LTE DIAG rules (SIM-less capable): NEW_CELL, TAC_DRIFT,
# PLMN_MISMATCH, CELL_RECONFIG (per-PCI MIB), PAGING_SPIKE (rolling median),
# PHY_RSSI_DROP. LTE serving-cell rules (armed when sim=READY + real telemetry):
# RAT_DOWNGRADE, RSRP_DROP. BLE tracker rule dormant (STANDBY_STACK_LOCKED).
import json, os, sqlite3, time

try:
    import watchdog_rules
except ImportError:
    from deck import watchdog_rules

DB = "/root/deck/rf.db"
STATE = "/data/adb/edge-core/deck_state.json"
LTE_STATE = "/data/adb/edge-core/lte_state.json"
MIB_OBS = "/data/adb/edge-core/mib_obs.json"
PAGING_OBS = "/data/adb/edge-core/paging_obs.json"
PHY_RSSI = "/data/adb/edge-core/phy_rssi.json"
RESET_FLAG = "/data/adb/edge-core/wd_reset"
BASE = "/root/deck/watchdog.json"
CONFIG = "/root/deck/watchdog_config.json"
OUT = "/data/adb/edge-core/watchdog_state.json"
CYCLE = 10
_hb = 0

ALERT_T = {}


def fresh(rule, key, cool=900):
    return watchdog_rules.is_fresh(ALERT_T, rule, key, time.time(), cool=cool)


def now():
    return time.strftime("%FT%T%z")


def _jload(path, default=None):
    try:
        with open(path, "r") as f:
            return json.load(f)
    except Exception:
        return default


def ha_push(entity, state, attrs):
    # Home Assistant REST push; best-effort sink for phone-side alerting
    try:
        import urllib.request
        with open("/root/deck/ha_token", "r") as f:
            tok = f.read().strip()
        req = urllib.request.Request(
            "http://172.20.10.8:8123/api/states/" + entity,
            data=json.dumps({"state": str(state), "attributes": attrs}).encode(),
            headers={"Authorization": "Bearer " + tok,
                     "Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=5).read()
    except Exception:
        pass


def run_cycle(
    base,
    alerts,
    cooldowns=None,
    *,
    db_path=None,
    state_path=None,
    lte_state_path=None,
    mib_obs_path=None,
    paging_obs_path=None,
    phy_rssi_path=None,
    reset_flag_path=None,
    base_path=None,
    out_path=None,
    config_path=None,
    now_ts=None,
    now_iso=None,
    push_fn=None,
    heartbeat_counter=None,
):
    """Execute one watchdog evaluation cycle and persist state atomically."""
    db_p = DB if db_path is None else db_path
    st_p = STATE if state_path is None else state_path
    lte_p = LTE_STATE if lte_state_path is None else lte_state_path
    mib_p = MIB_OBS if mib_obs_path is None else mib_obs_path
    pag_p = PAGING_OBS if paging_obs_path is None else paging_obs_path
    phy_p = PHY_RSSI if phy_rssi_path is None else phy_rssi_path
    rst_p = RESET_FLAG if reset_flag_path is None else reset_flag_path
    base_p = BASE if base_path is None else base_path
    out_p = OUT if out_path is None else out_path
    cfg_p = CONFIG if config_path is None else config_path
    push = ha_push if push_fn is None else push_fn
    cd = ALERT_T if cooldowns is None else cooldowns

    ts = time.time() if now_ts is None else float(now_ts)
    ts_iso = now() if now_iso is None else now_iso

    if rst_p and os.path.exists(rst_p):
        try:
            os.unlink(rst_p)
        except OSError:
            pass
        base = watchdog_rules.empty_baseline()
        cd.clear()
        alerts = [{"ts": ts_iso, "sev": "INFO", "rule": "BASELINE", "data": "cleared by operator"}]

    deck_state = _jload(st_p, {}) or {}
    lte_state = _jload(lte_p, {}) or {}
    mib_obs = _jload(mib_p, None)
    paging_obs = _jload(pag_p, None)
    phy_rssi = _jload(phy_p, None)
    cfg = watchdog_rules.load_config(cfg_p)

    db = sqlite3.connect(db_p, timeout=10)
    try:
        try:
            wifi_rows = db.execute("select bssid,ssid,mhz,rssi,cipher,last from wifi").fetchall()
        except Exception:
            wifi_rows = []
        watch_rows = {}
        try:
            wk = [r[0] for r in db.execute("SELECT key FROM watch") if r[0].startswith("w:")]
            for k in wk:
                r = db.execute("SELECT last FROM wifi WHERE bssid=?", (k[2:],)).fetchone()
                if r:
                    watch_rows[k] = r[0]
        except Exception:
            pass

        snapshot = {
            "wifi_rows": wifi_rows,
            "watch_rows": watch_rows,
            "cells": lte_state.get("cells") or [],
            "lte_state": lte_state,
            "deck_state": deck_state,
            "mib_obs": mib_obs,
            "paging_obs": paging_obs,
            "phy_rssi": phy_rssi,
        }
        res = watchdog_rules.evaluate_rules(
            snapshot=snapshot,
            base=base,
            config=cfg,
            cooldowns=cd,
            now_ts=ts,
            now_iso=ts_iso,
            existing_alerts=alerts,
        )
        alerts.extend(res["alerts"])
        for ev in res["events"]:
            db.execute("insert into events values(?,?,?,?)", ev)
        db.commit()
    finally:
        db.close()

    # push alerts newer than last cursor; HA link heartbeat once a minute
    for a in alerts:
        if "_pushed" not in a:
            a["_pushed"] = ts
            push("sensor.rfdeck_alert", a.get("rule"),
                 {"sev": a.get("sev"), "data": a.get("data"),
                  "key": a.get("key", ""), "ts": a.get("ts")})

    if heartbeat_counter is not None:
        if heartbeat_counter % 6 == 1:
            push("sensor.rfdeck_link", "LIVE", {"deck": "tb-x704v", "cycle": ts})

    alerts = alerts[-200:]
    out_doc = {
        "ts": ts_iso,
        "watch": "LIVE",
        "rules_active": res["rules_active"],
        "alerts": alerts[-50:],
        "baseline_bssids": len(base.get("bssids", {})),
    }
    tmp = out_p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(out_doc, f)
    os.replace(tmp, out_p)

    tmp = base_p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(base, f)
    os.replace(tmp, base_p)

    return base, alerts, out_doc


def main():
    base = watchdog_rules.empty_baseline()
    loaded = _jload(BASE, None)
    if isinstance(loaded, dict):
        base.update(loaded)
    alerts = []
    global _hb
    while True:
        _hb += 1
        base, alerts, _ = run_cycle(base, alerts, ALERT_T, heartbeat_counter=_hb)
        time.sleep(CYCLE)


if __name__ == "__main__":
    main()
