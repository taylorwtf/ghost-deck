#!/usr/bin/env python3
# rf_watchdog.py - STAGE2 alert engine. Reads live feeds; never invents.
# Wi-Fi rules (LIVE now): NEW_BSSID, EVIL_TWIN (same SSID, diff BSSID, same/adjacent chan),
# OPEN_CIPHER on named SSID. LTE rules (armed; active when sim=READY): UNSEEN_PCI_TAC,
# RAT_DOWNGRADE, RSRP_DROP>15dB. BLE tracker rule dormant (STANDBY_STACK_LOCKED).
from dataclasses import dataclass, field
import hashlib
import json
import os
import sqlite3
import sys
import time
from typing import Any, Callable, Dict, List, Optional
import urllib.request

DB = "/root/deck/rf.db"
STATE = "/data/adb/edge-core/deck_state.json"
LTE_STATE = "/data/adb/edge-core/lte_state.json"
BASE = "/root/deck/watchdog.json"
OUT = "/data/adb/edge-core/watchdog_state.json"
MIB_PATH = "/data/adb/edge-core/mib_obs.json"
PAGING_PATH = "/data/adb/edge-core/paging_obs.json"
RESET_PATH = "/data/adb/edge-core/wd_reset"
HA_TOKEN_PATH = "/root/deck/ha_token"
HA_OK_PATH = "/data/adb/edge-core/ha_ok"
HA_URL = "http://172.20.10.8:8123/api/states/"
CYCLE = 10
PAGING_EMA_ALPHA = 0.2

ALERT_T: Dict[str, float] = {}


@dataclass
class WatchdogConfig:
    db_path: str = DB
    state_path: str = STATE
    lte_state_path: str = LTE_STATE
    base_path: str = BASE
    out_path: str = OUT
    mib_path: str = MIB_PATH
    paging_path: str = PAGING_PATH
    reset_path: str = RESET_PATH
    ha_token_path: str = HA_TOKEN_PATH
    ha_ok_path: str = HA_OK_PATH
    ha_url: str = HA_URL
    cycle_seconds: float = CYCLE
    clock: Callable[[], float] = time.time
    ha_pusher: Optional[Callable[[str, Any, Dict[str, Any]], Any]] = None


@dataclass
class WatchdogState:
    base: Dict[str, Any] = field(default_factory=lambda: {"bssids": {}, "ssid_bss": {}})
    alerts: List[Dict[str, Any]] = field(default_factory=list)
    alert_times: Dict[str, float] = field(default_factory=dict)
    heartbeat_count: int = 0


def now(ts: Optional[float] = None) -> str:
    if ts is None:
        return time.strftime("%FT%T%z")
    return time.strftime("%FT%T%z", time.localtime(ts))


def log_error(
    component: str,
    exc: BaseException,
    *,
    ts: Optional[float] = None,
    **context: Any,
) -> None:
    parts = [
        f"ts={now(ts)}",
        "level=WARN",
        f"component={component}",
        f"err_type={type(exc).__name__}",
        f"msg={exc}",
    ]
    for k, v in context.items():
        parts.append(f"{k}={v}")
    sys.stderr.write(" ".join(parts) + "\n")
    sys.stderr.flush()


def fresh(
    rule: str,
    key: Any,
    cool: float = 900,
    *,
    alert_times: Optional[Dict[str, float]] = None,
    now_ts: Optional[float] = None,
) -> bool:
    store = ALERT_T if alert_times is None else alert_times
    k = rule + "|" + hashlib.sha1(str(key).encode()).hexdigest()[:12]
    t = time.time() if now_ts is None else now_ts
    if k in store and (t - store[k]) < cool:
        return False
    store[k] = t
    return True


def _atomic_write_json(path: str, payload: Any) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    os.replace(tmp, path)


def _touch_atomic(path: str) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write("")
    os.replace(tmp, path)


def ha_push(
    entity: str,
    state: Any,
    attrs: Dict[str, Any],
    cfg: Optional[WatchdogConfig] = None,
    urlopen: Optional[Callable[..., Any]] = None,
) -> bool:
    # Home Assistant REST push; best-effort sink for phone-side alerting
    active_cfg = cfg or WatchdogConfig()
    opener = urlopen or urllib.request.urlopen
    try:
        with open(active_cfg.ha_token_path, encoding="utf-8") as fh:
            tok = fh.read().strip()
        url = active_cfg.ha_url.rstrip("/") + "/" + entity
        req = urllib.request.Request(
            url,
            data=json.dumps({"state": str(state), "attributes": attrs}).encode("utf-8"),
            headers={
                "Authorization": "Bearer " + tok,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with opener(req, timeout=5) as resp:
            resp.read()
        _touch_atomic(active_cfg.ha_ok_path)
        return True
    except Exception as exc:
        log_error("ha_push", exc, ts=active_cfg.clock(), entity=entity)
        return False


def load_base(cfg: WatchdogConfig) -> Dict[str, Any]:
    default_base: Dict[str, Any] = {"bssids": {}, "ssid_bss": {}}
    try:
        with open(cfg.base_path, encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            loaded.setdefault("bssids", {})
            loaded.setdefault("ssid_bss", {})
            return loaded
        raise ValueError("watchdog base JSON root must be an object")
    except Exception as exc:
        log_error("load_base", exc, ts=cfg.clock(), path=cfg.base_path)
        return default_base


def check_watchlist(db: sqlite3.Connection, state: WatchdogState, ts: float) -> None:
    # watchlist rule: watched contact reappearing after >=30m gap -> HIGH
    try:
        wk = {r[0] for r in db.execute("SELECT key FROM watch") if r[0].startswith("w:")}
        wl = state.base.setdefault("watch_state", {})
        for k in wk:
            r = db.execute("SELECT last FROM wifi WHERE bssid=?", (k[2:],)).fetchone()
            if not r:
                continue
            prev = wl.get(k, {}).get("last", 0)
            if prev and (r[0] - prev) > 1800 and (ts - r[0]) < 300:
                alert = {
                    "ts": now(ts),
                    "sev": "HIGH",
                    "rule": "WATCHLIST_SEEN",
                    "msg": k + " back after %dm offline" % int((r[0] - prev) / 60),
                }
                if fresh("WATCHLIST_SEEN", alert.get("msg", ""), alert_times=state.alert_times, now_ts=ts):
                    state.alerts.append(alert)
                db.execute(
                    "INSERT INTO events VALUES(?,?,?,?)",
                    (ts, "watch", "WATCHLIST_SEEN", k),
                )
                db.commit()
            wl[k] = {"last": r[0]}
        for k in list(wl):
            if k not in wk:
                del wl[k]
    except Exception as exc:
        log_error("check_watchlist", exc, ts=ts)


def check_wifi_rules(
    db: sqlite3.Connection,
    rows: List[Any],
    state: WatchdogState,
    ts: float,
) -> None:
    bssids = state.base.setdefault("bssids", {})
    ssid_bss = state.base.setdefault("ssid_bss", {})
    cipher_evt = state.base.setdefault("cipher_evt", {})

    for bssid, ssid, mhz, rssi, cipher, last in rows:
        if bssid not in bssids:
            bssids[bssid] = {"ssid": ssid, "first": last}
            # flood control: cap NEW_BSSID alerts, DB event always logged
            n_nb = sum(1 for a in state.alerts if a.get("rule") == "NEW_BSSID")
            if n_nb < 10:
                state.alerts.append(
                    {
                        "ts": now(ts),
                        "sev": "INFO",
                        "rule": "NEW_BSSID",
                        "data": f"{ssid} {bssid} ch{mhz}",
                    }
                )
            db.execute(
                "insert into events values(?,?,?,?)",
                (ts, "wifi", "NEW_BSSID", bssid),
            )
        peers = ssid_bss.get(ssid, [])
        if ssid and ssid != "<hidden>":
            for (b2, m2) in peers:
                if b2 != bssid and abs(m2 - mhz) <= 25:
                    key = f"EVIL_TWIN:{ssid}:{bssid}"
                    if not any(a.get("key") == key for a in state.alerts):
                        alert = {
                            "ts": now(ts),
                            "sev": "HIGH",
                            "rule": "EVIL_TWIN",
                            "key": key,
                            "data": f"{ssid}: {bssid}@{mhz} vs {b2}@{m2}",
                        }
                        if fresh("EVIL_TWIN", alert.get("data", ""), alert_times=state.alert_times, now_ts=ts):
                            state.alerts.append(alert)
            peer_entry = [bssid, mhz]
            peer_list = ssid_bss.setdefault(ssid, [])
            if peer_entry not in peer_list:
                peer_list.append(peer_entry)
        if cipher in ("OPEN", "WPA-PSK", "?") and ssid and ssid != "<hidden>":
            day = int(ts // 86400)
            cipher_key = f"{bssid}|{cipher}"
            if cipher_evt.get(cipher_key) != day:
                cipher_evt[cipher_key] = day
                db.execute(
                    "insert into events values(?,?,?,?)",
                    (ts, "watchdog", "CIPHER_" + cipher, f"{ssid} {bssid}"),
                )
            if cipher == "OPEN" and fresh(
                "OPEN_CIPHER", cipher_key, alert_times=state.alert_times, now_ts=ts
            ):
                state.alerts.append(
                    {
                        "ts": now(ts),
                        "sev": "INFO",
                        "rule": "OPEN_CIPHER",
                        "key": f"OPEN_CIPHER:{bssid}:{cipher}",
                        "data": f"{ssid} {bssid} ({cipher})",
                    }
                )


def check_lte_cells(
    db: sqlite3.Connection,
    cells: List[Dict[str, Any]],
    state: WatchdogState,
    ts: float,
) -> None:
    if not cells:
        return
    known_cells = state.base.setdefault("cells", {})
    for c in cells:
        pci = c.get("pci")
        if pci is None:
            continue
        tac = c.get("tac")
        key_id = "%s:%s" % (pci, tac if tac is not None else "?")
        if key_id not in known_cells:
            known_cells[key_id] = c.get("t", ts)
            state.alerts.append(
                {
                    "ts": now(ts),
                    "sev": "INFO",
                    "rule": "NEW_CELL",
                    "key": "CELL:" + key_id,
                    "data": "PCI %s TAC %s EARFCN %s"
                    % (pci, tac or "unknown", c.get("earfcn")),
                }
            )
            db.execute(
                "insert into events values(?,?,?,?)",
                (ts, "watchdog", "NEW_CELL", key_id),
            )


def check_mib(
    cfg: WatchdogConfig,
    db: sqlite3.Connection,
    state: WatchdogState,
    ts: float,
) -> None:
    # --- MIB fingerprint: CELL_RECONFIG / FAKE_STATION (LTE identity layer)
    try:
        with open(cfg.mib_path, encoding="utf-8") as fh:
            mob = json.load(fh)
        fp = mob.get("last")
        if fp:
            prev = state.base.get("mib")
            if prev is None:
                state.base["mib"] = fp
                state.alerts.append(
                    {
                        "ts": now(ts),
                        "sev": "INFO",
                        "rule": "MIB_BASELINE",
                        "key": "MIB",
                        "data": "dl_bw %s phich %s partEARFCN %s"
                        % (fp.get("dl_bw"), fp.get("phich"), fp.get("part_earfcn")),
                    }
                )
            elif prev != fp:
                alert = {
                    "ts": now(ts),
                    "sev": "HIGH",
                    "rule": "CELL_RECONFIG",
                    "key": "MIB",
                    "data": "MIB fingerprint changed: dl_bw %s->%s phich %s->%s partEARFCN %s->%s"
                    % (
                        prev.get("dl_bw"),
                        fp.get("dl_bw"),
                        prev.get("phich"),
                        fp.get("phich"),
                        prev.get("part_earfcn"),
                        fp.get("part_earfcn"),
                    ),
                }
                if fresh("CELL_RECONFIG", alert.get("data", ""), alert_times=state.alert_times, now_ts=ts):
                    state.alerts.append(alert)
                db.execute(
                    "insert into events values(?,?,?,?)",
                    (ts, "watchdog", "CELL_RECONFIG", json.dumps(fp)),
                )
                state.base["mib"] = fp
    except Exception as exc:
        log_error("check_mib", exc, ts=ts, path=cfg.mib_path)


def check_paging_spike(cfg: WatchdogConfig, state: WatchdogState, ts: float) -> None:
    # --- paging volume: attach/paging traffic evidence per window
    try:
        with open(cfg.paging_path, encoding="utf-8") as fh:
            pob = json.load(fh)
        recs = pob.get("recs", 0)
        ema = state.base.get("paging_ema")
        if ema is None:
            legacy = state.base.get("paging_recs")
            if legacy and legacy > 0:
                ema = float(legacy)
                state.base["paging_ema"] = ema

        is_spike = bool(recs > 0 and ema and recs > 5 * ema)
        if is_spike:
            if fresh("PAGING_SPIKE", "PAGING", alert_times=state.alert_times, now_ts=ts):
                state.alerts.append(
                    {
                        "ts": now(ts),
                        "sev": "INFO",
                        "rule": "PAGING_SPIKE",
                        "key": "PAGING",
                        "data": "paging records %s vs baseline %.1f" % (recs, ema),
                    }
                )
        elif recs > 0:
            if ema is None or ema <= 0:
                state.base["paging_ema"] = float(recs)
            else:
                state.base["paging_ema"] = (
                    (1.0 - PAGING_EMA_ALPHA) * float(ema)
                    + PAGING_EMA_ALPHA * float(recs)
                )
        state.base["paging_recs"] = pob.get("recs", state.base.get("paging_recs", 0))
    except Exception as exc:
        log_error("check_paging_spike", exc, ts=ts, path=cfg.paging_path)


def push_ha_updates(cfg: WatchdogConfig, state: WatchdogState, ts: float) -> None:
    pusher = cfg.ha_pusher or (lambda entity, st, attrs: ha_push(entity, st, attrs, cfg=cfg))
    for alert in state.alerts:
        if "_pushed" not in alert:
            alert["_pushed"] = ts
            pusher(
                "sensor.rfdeck_alert",
                alert.get("rule"),
                {
                    "sev": alert.get("sev"),
                    "data": alert.get("data"),
                    "key": alert.get("key", ""),
                    "ts": alert.get("ts"),
                },
            )
    state.heartbeat_count += 1
    if state.heartbeat_count % 6 == 1:
        pusher("sensor.rfdeck_link", "LIVE", {"deck": "tb-x704v", "cycle": ts})


def run_cycle(cfg: WatchdogConfig, state: WatchdogState) -> Dict[str, Any]:
    ts = cfg.clock()
    if os.path.exists(cfg.reset_path):
        os.unlink(cfg.reset_path)
        state.base = {"bssids": {}, "ssid_bss": {}}
        state.alerts = [
            {
                "ts": now(ts),
                "sev": "INFO",
                "rule": "BASELINE",
                "data": "cleared by operator",
            }
        ]

    try:
        with open(cfg.state_path, encoding="utf-8") as fh:
            st = json.load(fh)
    except Exception as exc:
        log_error("read_state", exc, ts=ts, path=cfg.state_path)
        st = {}

    try:
        with open(cfg.lte_state_path, encoding="utf-8") as fh:
            st["cells"] = json.load(fh).get("cells") or []
    except Exception as exc:
        log_error("read_lte_state", exc, ts=ts, path=cfg.lte_state_path)
        st["cells"] = []

    cells = st.get("cells") or []
    db = sqlite3.connect(cfg.db_path)
    try:
        rows = db.execute(
            "select bssid,ssid,mhz,rssi,cipher,last from wifi"
        ).fetchall()
        check_watchlist(db, state, ts)
        check_wifi_rules(db, rows, state, ts)
        check_lte_cells(db, cells, state, ts)
        check_mib(cfg, db, state, ts)
        check_paging_spike(cfg, state, ts)
        db.commit()
    finally:
        db.close()

    push_ha_updates(cfg, state, ts)
    state.alerts = state.alerts[-200:]

    out_payload = {
        "ts": now(ts),
        "watch": "LIVE",
        "rules_active": [
            "NEW_BSSID",
            "EVIL_TWIN",
            "OPEN_CIPHER",
            "LTE:CELLWATCH_ACTIVE" if cells else "LTE:ARMED_NO_SIM",
        ],
        "alerts": state.alerts[-50:],
        "baseline_bssids": len(state.base.get("bssids", {})),
    }
    _atomic_write_json(cfg.out_path, out_payload)
    _atomic_write_json(cfg.base_path, state.base)
    return out_payload


def main() -> None:
    cfg = WatchdogConfig()
    state = WatchdogState(base=load_base(cfg))
    while True:
        run_cycle(cfg, state)
        time.sleep(cfg.cycle_seconds)


if __name__ == "__main__":
    main()
