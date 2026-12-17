#!/usr/bin/env python3
"""Pure-Python RF/LTE watchdog rule engine.

Offline-first, stdlib-only, and ZERO-MOCK compliant:
- Never invents RSRP, RSRQ, RAT, or SIM values when hardware data is absent.
- Evaluates Wi-Fi, SIM-less LTE DIAG, and SIM-gated serving-cell rules against
  immutable input snapshots and mutable baseline/cooldown state dicts.
"""

import hashlib
import json
import statistics
import time

DEFAULT_CONFIG = {
    "default_cooldown_s": 900,
    "open_cipher_cooldown_s": 900,
    "evil_twin_cooldown_s": 900,
    "watchlist_cooldown_s": 900,
    "tac_drift_cooldown_s": 900,
    "plmn_mismatch_cooldown_s": 900,
    "cell_reconfig_cooldown_s": 900,
    "paging_spike_cooldown_s": 900,
    "phy_rssi_drop_cooldown_s": 900,
    "rat_downgrade_cooldown_s": 900,
    "rsrp_drop_cooldown_s": 900,
    "new_bssid_max_alerts": 10,
    "evil_twin_mhz_delta": 25,
    "watchlist_gap_s": 1800,
    "watchlist_recent_s": 300,
    "paging_multiplier": 5.0,
    "paging_window_size": 12,
    "paging_min_samples": 1,
    "phy_rssi_drop_db": 15.0,
    "phy_rssi_window_size": 12,
    "phy_rssi_min_samples": 1,
    "rsrp_drop_db": 15.0,
    "rsrp_window_size": 12,
    "rsrp_min_samples": 1,
}

_CONFIG_BOUNDS = {
    "default_cooldown_s": (0, 86400 * 7, False),
    "open_cipher_cooldown_s": (0, 86400 * 7, False),
    "evil_twin_cooldown_s": (0, 86400 * 7, False),
    "watchlist_cooldown_s": (0, 86400 * 7, False),
    "tac_drift_cooldown_s": (0, 86400 * 7, False),
    "plmn_mismatch_cooldown_s": (0, 86400 * 7, False),
    "cell_reconfig_cooldown_s": (0, 86400 * 7, False),
    "paging_spike_cooldown_s": (0, 86400 * 7, False),
    "phy_rssi_drop_cooldown_s": (0, 86400 * 7, False),
    "rat_downgrade_cooldown_s": (0, 86400 * 7, False),
    "rsrp_drop_cooldown_s": (0, 86400 * 7, False),
    "new_bssid_max_alerts": (0, 1000, True),
    "evil_twin_mhz_delta": (0, 500, False),
    "watchlist_gap_s": (1, 86400 * 30, False),
    "watchlist_recent_s": (1, 86400, False),
    "paging_multiplier": (1.01, 1000.0, False),
    "paging_window_size": (1, 500, True),
    "paging_min_samples": (1, 500, True),
    "phy_rssi_drop_db": (0.1, 120.0, False),
    "phy_rssi_window_size": (1, 500, True),
    "phy_rssi_min_samples": (1, 500, True),
    "rsrp_drop_db": (0.1, 120.0, False),
    "rsrp_window_size": (1, 500, True),
    "rsrp_min_samples": (1, 500, True),
}

RAT_RANK = {
    "NR": 5,
    "5G": 5,
    "NR_SA": 5,
    "NR_NSA": 5,
    "LTE": 4,
    "4G": 4,
    "EUTRAN": 4,
    "E-UTRAN": 4,
    "LTE_CA": 4,
    "UMTS": 3,
    "3G": 3,
    "HSPA": 3,
    "HSPA+": 3,
    "HSDPA": 3,
    "HSUPA": 3,
    "WCDMA": 3,
    "UTRAN": 3,
    "TD_SCDMA": 3,
    "EVDO": 3,
    "GSM": 2,
    "2G": 2,
    "EDGE": 2,
    "GPRS": 2,
    "GERAN": 2,
    "1XRTT": 2,
    "CDMA": 2,
}

MIB_FP_KEYS = ("dl_bw", "phich", "sched_br", "siunchanged", "part_earfcn")
OPEN_CIPHERS = ("OPEN", "WPA-PSK")


def _is_number(val):
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def load_config(path=None, overrides=None):
    """Load threshold overrides from an optional local JSON file with safe defaults."""
    cfg = dict(DEFAULT_CONFIG)
    raw = None
    if path:
        try:
            with open(path, "r") as f:
                raw = json.load(f)
        except Exception:
            raw = None
    if isinstance(raw, dict):
        _apply_overrides(cfg, raw)
    if isinstance(overrides, dict):
        _apply_overrides(cfg, overrides)
    return cfg


def _apply_overrides(cfg, raw):
    for key, val in raw.items():
        if key not in DEFAULT_CONFIG:
            continue
        if not _is_number(val):
            continue
        lo, hi, must_int = _CONFIG_BOUNDS[key]
        if must_int:
            if isinstance(val, float) and not val.is_integer():
                continue
            val = int(val)
        if lo <= val <= hi:
            cfg[key] = val


def empty_baseline():
    """Return a clean watchdog baseline dictionary."""
    return {
        "bssids": {},
        "ssid_bss": {},
        "cipher_evt": {},
        "watch_state": {},
        "cells": {},
        "pci_cells": {},
        "mibs_by_pci": {},
        "paging_window": [],
        "phy_rssi_window": [],
        "rsrp_window": [],
    }


def is_fresh(cooldowns, rule, key, now_ts, cool=900):
    """Return True if (rule, key) is outside its cooldown window, updating cooldowns."""
    digest = hashlib.sha1(str(key).encode("utf-8", "replace")).hexdigest()[:12]
    ck = "%s|%s" % (rule, digest)
    prev = cooldowns.get(ck)
    if prev is not None and (now_ts - prev) < cool:
        return False
    cooldowns[ck] = now_ts
    return True


def _fmt_plmn(mcc, mnc):
    def _part(v):
        if v is None:
            return "?"
        if isinstance(v, (list, tuple)):
            return "".join(str(x) for x in v)
        return str(v)

    return "%s-%s" % (_part(mcc), _part(mnc))


def _norm_mib(fp):
    return {k: fp.get(k) for k in MIB_FP_KEYS}


def _extract_mib_observations(mib_obs):
    if not isinstance(mib_obs, dict):
        return []
    obs = []
    fps = mib_obs.get("fps")
    if isinstance(fps, list):
        for item in fps:
            if isinstance(item, dict) and any(item.get(k) is not None for k in MIB_FP_KEYS):
                obs.append(item)
    by_pci = mib_obs.get("by_pci")
    if not obs and isinstance(by_pci, dict):
        for pci_k, item in by_pci.items():
            if isinstance(item, dict) and any(item.get(k) is not None for k in MIB_FP_KEYS):
                rec = dict(item)
                if rec.get("pci") is None:
                    rec["pci"] = pci_k
                obs.append(rec)
    last = mib_obs.get("last")
    if isinstance(last, dict) and any(last.get(k) is not None for k in MIB_FP_KEYS):
        if not obs or obs[-1] != last:
            obs.append(last)
    return obs


def _migrate_legacy_cells(base):
    """Migrate legacy base['cells'] ('pci:tac' -> ts) into per-PCI base['pci_cells']."""
    pci_cells = base.setdefault("pci_cells", {})
    legacy = base.get("cells")
    if not pci_cells and isinstance(legacy, dict):
        for key_id, seen_ts in legacy.items():
            if not isinstance(key_id, str) or ":" not in key_id:
                continue
            pci_s, tac_s = key_id.split(":", 1)
            tac_val = None if tac_s in ("", "?", "None") else tac_s
            try:
                tac_val = int(tac_val) if tac_val is not None else None
            except (TypeError, ValueError):
                pass
            if pci_s not in pci_cells:
                try:
                    pci_num = int(pci_s)
                except ValueError:
                    pci_num = pci_s
                pci_cells[pci_s] = {
                    "pci": pci_num,
                    "tac": tac_val,
                    "mcc": None,
                    "mnc": None,
                    "earfcn": None,
                    "first": seen_ts,
                    "last": seen_ts,
                }
    return pci_cells


def _resolve_serving_telemetry(snapshot):
    lte_state = snapshot.get("lte_state") or {}
    deck_state = snapshot.get("deck_state") or {}
    modem = snapshot.get("modem_telemetry") or {}
    serving = lte_state.get("serving") if isinstance(lte_state.get("serving"), dict) else {}

    sim = lte_state.get("sim")
    if not sim:
        sim = deck_state.get("lte_sim")
    if not sim:
        sim = modem.get("sim")

    rat = None
    for src in (modem, lte_state, serving):
        v = src.get("rat")
        if isinstance(v, str) and v.strip():
            rat = v.strip().upper()
            break

    rsrp = None
    for src in (modem, lte_state, serving):
        v = src.get("rsrp")
        if _is_number(v):
            rsrp = float(v)
            break

    return sim, rat, rsrp


def _rat_rank(rat):
    if not isinstance(rat, str):
        return None
    return RAT_RANK.get(rat.strip().upper())


def evaluate_rules(
    snapshot,
    base,
    config=None,
    cooldowns=None,
    now_ts=None,
    now_iso=None,
    existing_alerts=None,
):
    """Evaluate all Wi-Fi and LTE watchdog rules for a single cycle.

    Args:
        snapshot: dict with optional keys:
            wifi_rows: list of (bssid, ssid, mhz, rssi, cipher, last) tuples
            watch_rows: dict mapping "w:<bssid>" -> last_seen_ts (or None)
            cells: list of LTE cell dicts
            lte_state: dict from lte_state.json
            deck_state: dict from deck_state.json
            mib_obs: dict from mib_obs.json
            paging_obs: dict from paging_obs.json
            phy_rssi: dict from phy_rssi.json
            modem_telemetry: optional dict with real modem rat/rsrp/rsrq
        base: mutable baseline dict (updated in-place)
        config: optional threshold config dict (defaults to DEFAULT_CONFIG)
        cooldowns: optional mutable dict for cooldown timestamps
        now_ts: optional float epoch seconds (defaults to time.time())
        now_iso: optional ISO timestamp string
        existing_alerts: optional list of prior alerts in memory (for caps/dedupe)

    Returns:
        dict with keys:
            alerts: list of newly emitted alert dicts
            events: list of (ts, src, kind, data) tuples for SQLite events table
            rules_active: list of rule status strings (armed or STANDBY_*)
            base: updated baseline dict
    """
    cfg = load_config(overrides=config) if config is not None else dict(DEFAULT_CONFIG)
    if cooldowns is None:
        cooldowns = {}
    ts = float(time.time() if now_ts is None else now_ts)
    ts_iso = now_iso if now_iso is not None else time.strftime("%FT%T%z", time.localtime(ts))
    prior_alerts = list(existing_alerts) if existing_alerts else []

    base.setdefault("bssids", {})
    base.setdefault("ssid_bss", {})
    base.setdefault("cipher_evt", {})
    base.setdefault("watch_state", {})
    base.setdefault("cells", {})
    pci_cells = _migrate_legacy_cells(base)
    mibs_by_pci = base.setdefault("mibs_by_pci", {})
    paging_window = base.setdefault("paging_window", [])
    phy_rssi_window = base.setdefault("phy_rssi_window", [])
    rsrp_window = base.setdefault("rsrp_window", [])

    new_alerts = []
    new_events = []

    def all_alerts():
        return prior_alerts + new_alerts

    # 1. Watchlist rule
    watch_rows = snapshot.get("watch_rows") or {}
    if isinstance(watch_rows, dict):
        wl = base["watch_state"]
        for k, last_seen in watch_rows.items():
            if not isinstance(k, str) or not k.startswith("w:"):
                continue
            if last_seen is None:
                continue
            prev = wl.get(k, {}).get("last", 0)
            if (
                prev
                and (last_seen - prev) > cfg["watchlist_gap_s"]
                and (ts - last_seen) < cfg["watchlist_recent_s"]
            ):
                msg = "%s back after %dm offline" % (k, int((last_seen - prev) / 60))
                if is_fresh(cooldowns, "WATCHLIST_SEEN", msg, ts, cfg["watchlist_cooldown_s"]):
                    new_alerts.append({
                        "ts": ts_iso,
                        "sev": "HIGH",
                        "rule": "WATCHLIST_SEEN",
                        "key": "WATCH:" + k,
                        "data": msg,
                        "msg": msg,
                    })
                new_events.append((ts, "watch", "WATCHLIST_SEEN", k))
            wl[k] = {"last": last_seen}
        for k in list(wl):
            if k not in watch_rows:
                del wl[k]

    # 2. Wi-Fi rules: NEW_BSSID, EVIL_TWIN, OPEN_CIPHER
    wifi_rows = snapshot.get("wifi_rows") or []
    for row in wifi_rows:
        bssid, ssid, mhz, rssi, cipher, last = row
        if bssid not in base["bssids"]:
            base["bssids"][bssid] = {"ssid": ssid, "first": last}
            n_nb = sum(1 for a in all_alerts() if a.get("rule") == "NEW_BSSID")
            if n_nb < cfg["new_bssid_max_alerts"]:
                new_alerts.append({
                    "ts": ts_iso,
                    "sev": "INFO",
                    "rule": "NEW_BSSID",
                    "data": "%s %s ch%s" % (ssid, bssid, mhz),
                })
            new_events.append((ts, "wifi", "NEW_BSSID", bssid))

        if ssid and ssid != "<hidden>":
            peers = base["ssid_bss"].get(ssid, [])
            for b2, m2 in peers:
                if b2 != bssid and _is_number(mhz) and _is_number(m2) and abs(m2 - mhz) <= cfg["evil_twin_mhz_delta"]:
                    key = "EVIL_TWIN:%s:%s" % (ssid, bssid)
                    if not any(a.get("key") == key for a in all_alerts()):
                        data = "%s: %s@%s vs %s@%s" % (ssid, bssid, mhz, b2, m2)
                        if is_fresh(cooldowns, "EVIL_TWIN", data, ts, cfg["evil_twin_cooldown_s"]):
                            new_alerts.append({
                                "ts": ts_iso,
                                "sev": "HIGH",
                                "rule": "EVIL_TWIN",
                                "key": key,
                                "data": data,
                            })
            peer_entry = [bssid, mhz]
            peer_list = base["ssid_bss"].setdefault(ssid, [])
            if peer_entry not in peer_list:
                peer_list.append(peer_entry)

            # OPEN_CIPHER: alert on OPEN or WPA-PSK, skip "?" from dumpsys_bss fallback
            if cipher in OPEN_CIPHERS:
                c_key = "OPEN_CIPHER:%s:%s" % (bssid, cipher)
                c_data = "%s %s cipher=%s" % (ssid, bssid, cipher)
                if is_fresh(cooldowns, "OPEN_CIPHER", bssid + "|" + cipher, ts, cfg["open_cipher_cooldown_s"]):
                    new_alerts.append({
                        "ts": ts_iso,
                        "sev": "HIGH",
                        "rule": "OPEN_CIPHER",
                        "key": c_key,
                        "data": c_data,
                    })
                day = int(ts // 86400)
                ce = base["cipher_evt"]
                if ce.get(bssid + "|" + cipher) != day:
                    ce[bssid + "|" + cipher] = day
                    new_events.append((ts, "watchdog", "CIPHER_" + cipher, "%s %s" % (ssid, bssid)))

    # 3. LTE per-PCI cell identity rules: NEW_CELL, TAC_DRIFT, PLMN_MISMATCH
    lte_state = snapshot.get("lte_state") or {}
    cells = snapshot.get("cells")
    if cells is None:
        cells = lte_state.get("cells") or []

    for c in cells:
        if not isinstance(c, dict):
            continue
        pci = c.get("pci")
        if pci is None:
            continue
        pci_key = str(pci)
        tac = c.get("tac")
        mcc = c.get("mcc")
        mnc = c.get("mnc")
        earfcn = c.get("earfcn")
        seen_t = c.get("t", ts)

        legacy_key = "%s:%s" % (pci, tac if tac is not None else "?")
        base["cells"][legacy_key] = seen_t

        if pci_key not in pci_cells:
            pci_cells[pci_key] = {
                "pci": pci,
                "tac": tac,
                "mcc": mcc,
                "mnc": mnc,
                "earfcn": earfcn,
                "first": seen_t,
                "last": seen_t,
            }
            new_alerts.append({
                "ts": ts_iso,
                "sev": "INFO",
                "rule": "NEW_CELL",
                "key": "CELL:" + legacy_key,
                "data": "PCI %s TAC %s EARFCN %s" % (
                    pci,
                    tac if tac is not None else "unknown",
                    earfcn,
                ),
            })
            new_events.append((ts, "watchdog", "NEW_CELL", legacy_key))
        else:
            prev = pci_cells[pci_key]
            prev_tac = prev.get("tac")
            if prev_tac is not None and tac is not None and tac != prev_tac:
                t_key = "%s:%s->%s" % (pci_key, prev_tac, tac)
                t_data = "PCI %s TAC changed %s->%s EARFCN %s" % (pci, prev_tac, tac, earfcn)
                if is_fresh(cooldowns, "TAC_DRIFT", t_key, ts, cfg["tac_drift_cooldown_s"]):
                    new_alerts.append({
                        "ts": ts_iso,
                        "sev": "HIGH",
                        "rule": "TAC_DRIFT",
                        "key": "TAC_DRIFT:" + pci_key,
                        "data": t_data,
                    })
                new_events.append((ts, "watchdog", "TAC_DRIFT", t_key))
                prev["tac"] = tac
            elif prev_tac is None and tac is not None:
                prev["tac"] = tac

            prev_mcc = prev.get("mcc")
            prev_mnc = prev.get("mnc")
            mcc_changed = prev_mcc is not None and mcc is not None and mcc != prev_mcc
            mnc_changed = prev_mnc is not None and mnc is not None and mnc != prev_mnc
            if mcc_changed or mnc_changed:
                old_plmn = _fmt_plmn(prev_mcc, prev_mnc)
                new_plmn = _fmt_plmn(
                    mcc if mcc is not None else prev_mcc,
                    mnc if mnc is not None else prev_mnc,
                )
                p_key = "%s:%s->%s" % (pci_key, old_plmn, new_plmn)
                p_data = "PCI %s PLMN changed %s->%s EARFCN %s" % (pci, old_plmn, new_plmn, earfcn)
                if is_fresh(cooldowns, "PLMN_MISMATCH", p_key, ts, cfg["plmn_mismatch_cooldown_s"]):
                    new_alerts.append({
                        "ts": ts_iso,
                        "sev": "HIGH",
                        "rule": "PLMN_MISMATCH",
                        "key": "PLMN_MISMATCH:" + pci_key,
                        "data": p_data,
                    })
                new_events.append((ts, "watchdog", "PLMN_MISMATCH", p_key))
                if mcc is not None:
                    prev["mcc"] = mcc
                if mnc is not None:
                    prev["mnc"] = mnc
            else:
                if prev_mcc is None and mcc is not None:
                    prev["mcc"] = mcc
                if prev_mnc is None and mnc is not None:
                    prev["mnc"] = mnc

            prev["last"] = seen_t
            if earfcn is not None:
                prev["earfcn"] = earfcn

    # 4. Per-PCI MIB fingerprint rule: CELL_RECONFIG
    mib_obs = snapshot.get("mib_obs")
    mib_entries = _extract_mib_observations(mib_obs)
    for fp in mib_entries:
        pci = fp.get("pci")
        pci_key = str(pci) if pci is not None else "global"
        norm = _norm_mib(fp)
        prev_fp = mibs_by_pci.get(pci_key)
        if prev_fp is None:
            mibs_by_pci[pci_key] = norm
            new_alerts.append({
                "ts": ts_iso,
                "sev": "INFO",
                "rule": "MIB_BASELINE",
                "key": "MIB:" + pci_key,
                "data": "PCI %s dl_bw %s phich %s partEARFCN %s" % (
                    pci_key,
                    norm.get("dl_bw"),
                    norm.get("phich"),
                    norm.get("part_earfcn"),
                ),
            })
        elif prev_fp != norm:
            data = "PCI %s MIB fingerprint changed: dl_bw %s->%s phich %s->%s partEARFCN %s->%s" % (
                pci_key,
                prev_fp.get("dl_bw"),
                norm.get("dl_bw"),
                prev_fp.get("phich"),
                norm.get("phich"),
                prev_fp.get("part_earfcn"),
                norm.get("part_earfcn"),
            )
            if is_fresh(cooldowns, "CELL_RECONFIG", pci_key + "|" + data, ts, cfg["cell_reconfig_cooldown_s"]):
                new_alerts.append({
                    "ts": ts_iso,
                    "sev": "HIGH",
                    "rule": "CELL_RECONFIG",
                    "key": "MIB:" + pci_key,
                    "data": data,
                })
            new_events.append((ts, "watchdog", "CELL_RECONFIG", json.dumps(fp)))
            mibs_by_pci[pci_key] = norm

    # 5. Rolling-median paging spike rule: PAGING_SPIKE
    paging_obs = snapshot.get("paging_obs")
    has_paging = isinstance(paging_obs, dict) and _is_number(paging_obs.get("recs"))
    if has_paging:
        pob_ts = paging_obs.get("ts")
        if pob_ts is None or pob_ts != base.get("paging_last_ts"):
            recs = paging_obs.get("recs", 0)
            if pob_ts is not None:
                base["paging_last_ts"] = pob_ts
            is_spike = False
            if recs > 0 and len(paging_window) >= cfg["paging_min_samples"]:
                med = statistics.median(paging_window)
                if med > 0 and recs > cfg["paging_multiplier"] * med:
                    is_spike = True
                    data = "paging records %s vs rolling median %.1f" % (recs, med)
                    if is_fresh(cooldowns, "PAGING_SPIKE", "PAGING", ts, cfg["paging_spike_cooldown_s"]):
                        new_alerts.append({
                            "ts": ts_iso,
                            "sev": "INFO",
                            "rule": "PAGING_SPIKE",
                            "key": "PAGING",
                            "data": data,
                        })
                    new_events.append((ts, "watchdog", "PAGING_SPIKE", "%s vs %.1f" % (recs, med)))
            if not is_spike and recs > 0:
                paging_window.append(recs)
                max_win = int(cfg["paging_window_size"])
                if len(paging_window) > max_win:
                    del paging_window[:-max_win]
            if paging_window:
                base["paging_recs"] = statistics.median(paging_window)

    # 6. Rolling-median PHY RSSI drop rule: PHY_RSSI_DROP
    phy_rssi = snapshot.get("phy_rssi")
    has_phy = (
        isinstance(phy_rssi, dict)
        and _is_number(phy_rssi.get("last_rssi"))
        and -140 <= phy_rssi["last_rssi"] <= -20
    )
    if has_phy:
        phy_ts = phy_rssi.get("ts")
        if phy_ts is None or phy_ts != base.get("phy_rssi_last_ts"):
            rssi_val = float(phy_rssi["last_rssi"])
            if phy_ts is not None:
                base["phy_rssi_last_ts"] = phy_ts
            is_drop = False
            if len(phy_rssi_window) >= cfg["phy_rssi_min_samples"]:
                med_rssi = statistics.median(phy_rssi_window)
                drop = med_rssi - rssi_val
                if drop > cfg["phy_rssi_drop_db"]:
                    is_drop = True
                    data = "PHY RSSI dropped %.1fdB (%.1f -> %.1f dBm)" % (drop, med_rssi, rssi_val)
                    if is_fresh(cooldowns, "PHY_RSSI_DROP", "PHY_RSSI", ts, cfg["phy_rssi_drop_cooldown_s"]):
                        new_alerts.append({
                            "ts": ts_iso,
                            "sev": "HIGH",
                            "rule": "PHY_RSSI_DROP",
                            "key": "PHY_RSSI_DROP",
                            "data": data,
                        })
                    new_events.append((ts, "watchdog", "PHY_RSSI_DROP", "%.1f->%.1f" % (med_rssi, rssi_val)))
            if not is_drop:
                phy_rssi_window.append(rssi_val)
                max_win = int(cfg["phy_rssi_window_size"])
                if len(phy_rssi_window) > max_win:
                    del phy_rssi_window[:-max_win]

    # 7. SIM-gated serving-cell rules: RAT_DOWNGRADE, RSRP_DROP (ZERO-MOCK)
    sim, cur_rat, cur_rsrp = _resolve_serving_telemetry(snapshot)
    sim_ready = sim == "READY"
    cur_rat_rank = _rat_rank(cur_rat) if sim_ready else None
    rat_armed = sim_ready and cur_rat_rank is not None
    rsrp_armed = sim_ready and cur_rsrp is not None

    if rat_armed:
        prev_rat = base.get("serving_rat")
        prev_rank = base.get("serving_rat_rank")
        if prev_rank is not None and cur_rat_rank < prev_rank:
            data = "RAT downgraded %s->%s" % (prev_rat, cur_rat)
            if is_fresh(cooldowns, "RAT_DOWNGRADE", "%s->%s" % (prev_rat, cur_rat), ts, cfg["rat_downgrade_cooldown_s"]):
                new_alerts.append({
                    "ts": ts_iso,
                    "sev": "HIGH",
                    "rule": "RAT_DOWNGRADE",
                    "key": "RAT_DOWNGRADE",
                    "data": data,
                })
            new_events.append((ts, "watchdog", "RAT_DOWNGRADE", "%s->%s" % (prev_rat, cur_rat)))
        base["serving_rat"] = cur_rat
        base["serving_rat_rank"] = cur_rat_rank

    if rsrp_armed:
        is_rsrp_drop = False
        if len(rsrp_window) >= cfg["rsrp_min_samples"]:
            med_rsrp = statistics.median(rsrp_window)
            drop = med_rsrp - cur_rsrp
            if drop > cfg["rsrp_drop_db"]:
                is_rsrp_drop = True
                data = "RSRP dropped %.1fdB (%.1f -> %.1f dBm)" % (drop, med_rsrp, cur_rsrp)
                if is_fresh(cooldowns, "RSRP_DROP", "RSRP", ts, cfg["rsrp_drop_cooldown_s"]):
                    new_alerts.append({
                        "ts": ts_iso,
                        "sev": "HIGH",
                        "rule": "RSRP_DROP",
                        "key": "RSRP_DROP",
                        "data": data,
                    })
                new_events.append((ts, "watchdog", "RSRP_DROP", "%.1f->%.1f" % (med_rsrp, cur_rsrp)))
        if not is_rsrp_drop:
            rsrp_window.append(cur_rsrp)
            max_win = int(cfg["rsrp_window_size"])
            if len(rsrp_window) > max_win:
                del rsrp_window[:-max_win]

    # 8. Accurate rules_active reporting
    has_cells = bool(cells)
    has_mib = bool(mib_entries)
    rules_active = [
        "NEW_BSSID",
        "EVIL_TWIN",
        "OPEN_CIPHER",
        "WATCHLIST_SEEN",
        "NEW_CELL" if has_cells else "NEW_CELL:STANDBY_NO_CELLS",
        "TAC_DRIFT" if has_cells else "TAC_DRIFT:STANDBY_NO_CELLS",
        "PLMN_MISMATCH" if has_cells else "PLMN_MISMATCH:STANDBY_NO_CELLS",
        "CELL_RECONFIG" if has_mib else "CELL_RECONFIG:STANDBY_NO_MIB",
        "PAGING_SPIKE" if has_paging else "PAGING_SPIKE:STANDBY_NO_PAGING",
        "PHY_RSSI_DROP" if has_phy else "PHY_RSSI_DROP:STANDBY_NO_PHY",
        (
            "RAT_DOWNGRADE"
            if rat_armed
            else ("RAT_DOWNGRADE:STANDBY_NO_TELEMETRY" if sim_ready else "RAT_DOWNGRADE:STANDBY_NO_SIM")
        ),
        (
            "RSRP_DROP"
            if rsrp_armed
            else ("RSRP_DROP:STANDBY_NO_TELEMETRY" if sim_ready else "RSRP_DROP:STANDBY_NO_SIM")
        ),
        "BLE_TRACKER:STANDBY_STACK_LOCKED",
    ]

    return {
        "alerts": new_alerts,
        "events": new_events,
        "rules_active": rules_active,
        "base": base,
    }
