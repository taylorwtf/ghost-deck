import json
import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest

DECK_DIR = str(Path(__file__).resolve().parent.parent / "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import rf_watchdog  # noqa: E402
import watchdog_rules  # noqa: E402


# ---------------------------------------------------------------------------
# Wi-Fi rules: NEW_BSSID, EVIL_TWIN, OPEN_CIPHER, WATCHLIST_SEEN
# ---------------------------------------------------------------------------

def test_new_bssid_and_flood_cap():
    base = watchdog_rules.empty_baseline()
    cooldowns = {}
    rows = [
        (f"aa:bb:cc:dd:ee:{i:02x}", f"NET_{i}", 2412, -60, "WPA2-PSK", 1000.0)
        for i in range(15)
    ]
    res = watchdog_rules.evaluate_rules(
        {"wifi_rows": rows}, base, cooldowns=cooldowns, now_ts=1000.0
    )
    nb_alerts = [a for a in res["alerts"] if a["rule"] == "NEW_BSSID"]
    nb_events = [e for e in res["events"] if e[2] == "NEW_BSSID"]
    assert len(nb_alerts) == watchdog_rules.DEFAULT_CONFIG["new_bssid_max_alerts"]
    assert len(nb_events) == 15
    assert len(base["bssids"]) == 15

    # Second cycle with same BSSIDs produces zero NEW_BSSID alerts
    res2 = watchdog_rules.evaluate_rules(
        {"wifi_rows": rows}, base, cooldowns=cooldowns, now_ts=1010.0,
        existing_alerts=res["alerts"],
    )
    assert [a for a in res2["alerts"] if a["rule"] == "NEW_BSSID"] == []


def test_evil_twin_adjacent_channel_and_cooldown():
    base = watchdog_rules.empty_baseline()
    cooldowns = {}
    # Seed legitimate AP
    r1 = watchdog_rules.evaluate_rules(
        {"wifi_rows": [("00:11:22:33:44:01", "CORP_WIFI", 2437, -55, "WPA2-PSK", 1000.0)]},
        base, cooldowns=cooldowns, now_ts=1000.0,
    )
    assert not [a for a in r1["alerts"] if a["rule"] == "EVIL_TWIN"]

    # Distant 5GHz channel should not trigger EVIL_TWIN
    r2 = watchdog_rules.evaluate_rules(
        {"wifi_rows": [("00:11:22:33:44:02", "CORP_WIFI", 5180, -60, "WPA2-PSK", 1010.0)]},
        base, cooldowns=cooldowns, now_ts=1010.0, existing_alerts=r1["alerts"],
    )
    assert not [a for a in r2["alerts"] if a["rule"] == "EVIL_TWIN"]

    # Adjacent 2.4GHz channel BSSID triggers EVIL_TWIN (HIGH)
    r3 = watchdog_rules.evaluate_rules(
        {"wifi_rows": [("00:11:22:33:44:03", "CORP_WIFI", 2442, -45, "WPA2-PSK", 1020.0)]},
        base, cooldowns=cooldowns, now_ts=1020.0, existing_alerts=r1["alerts"] + r2["alerts"],
    )
    et = [a for a in r3["alerts"] if a["rule"] == "EVIL_TWIN"]
    assert len(et) == 1
    assert et[0]["sev"] == "HIGH"

    # Cooldown suppresses duplicate even if existing_alerts is cleared
    r4 = watchdog_rules.evaluate_rules(
        {"wifi_rows": [("00:11:22:33:44:03", "CORP_WIFI", 2442, -45, "WPA2-PSK", 1030.0)]},
        base, cooldowns=cooldowns, now_ts=1030.0, existing_alerts=[],
    )
    assert not [a for a in r4["alerts"] if a["rule"] == "EVIL_TWIN"]


def test_open_cipher_alerts_for_open_and_wpa_psk_and_ignores_question_mark():
    base = watchdog_rules.empty_baseline()
    cooldowns = {}
    rows = [
        ("aa:00:00:00:00:01", "CafeFree", 2412, -55, "OPEN", 1000.0),
        ("aa:00:00:00:00:02", "LegacyRouter", 2437, -60, "WPA-PSK", 1000.0),
        ("aa:00:00:00:00:03", "DumpsysFallback", 2462, -65, "?", 1000.0),
        ("aa:00:00:00:00:04", "<hidden>", 2412, -70, "OPEN", 1000.0),
        ("aa:00:00:00:00:05", "ModernNet", 5180, -50, "WPA2-PSK", 1000.0),
    ]
    res = watchdog_rules.evaluate_rules(
        {"wifi_rows": rows}, base, cooldowns=cooldowns, now_ts=1000.0
    )
    oc_alerts = [a for a in res["alerts"] if a["rule"] == "OPEN_CIPHER"]
    assert len(oc_alerts) == 2
    keys = {a["key"] for a in oc_alerts}
    assert "OPEN_CIPHER:aa:00:00:00:00:01:OPEN" in keys
    assert "OPEN_CIPHER:aa:00:00:00:00:02:WPA-PSK" in keys
    assert all(a["sev"] == "HIGH" for a in oc_alerts)

    # "?" must never generate CIPHER_? event or OPEN_CIPHER alert
    cipher_events = [e for e in res["events"] if e[2].startswith("CIPHER_")]
    assert {e[2] for e in cipher_events} == {"CIPHER_OPEN", "CIPHER_WPA-PSK"}

    # Cooldown suppresses re-alerting within cooldown window
    res_cool = watchdog_rules.evaluate_rules(
        {"wifi_rows": rows}, base, cooldowns=cooldowns, now_ts=1100.0
    )
    assert [a for a in res_cool["alerts"] if a["rule"] == "OPEN_CIPHER"] == []

    # After cooldown expires, OPEN_CIPHER re-emits
    res_after = watchdog_rules.evaluate_rules(
        {"wifi_rows": rows}, base, cooldowns=cooldowns, now_ts=2000.0
    )
    assert len([a for a in res_after["alerts"] if a["rule"] == "OPEN_CIPHER"]) == 2


def test_watchlist_seen_after_gap():
    base = watchdog_rules.empty_baseline()
    cooldowns = {}
    # Initial sighting at t=1000
    r1 = watchdog_rules.evaluate_rules(
        {"watch_rows": {"w:de:ad:be:ef:00:01": 1000.0}},
        base, cooldowns=cooldowns, now_ts=1010.0,
    )
    assert not [a for a in r1["alerts"] if a["rule"] == "WATCHLIST_SEEN"]

    # Reappears after 35m (2100s) offline, within 300s of now_ts
    r2 = watchdog_rules.evaluate_rules(
        {"watch_rows": {"w:de:ad:be:ef:00:01": 3100.0}},
        base, cooldowns=cooldowns, now_ts=3120.0,
    )
    wl = [a for a in r2["alerts"] if a["rule"] == "WATCHLIST_SEEN"]
    assert len(wl) == 1
    assert wl[0]["sev"] == "HIGH"


# ---------------------------------------------------------------------------
# LTE per-PCI identity rules: NEW_CELL, TAC_DRIFT, PLMN_MISMATCH
# ---------------------------------------------------------------------------

def test_per_pci_new_cell_tac_drift_and_plmn_mismatch():
    base = watchdog_rules.empty_baseline()
    cooldowns = {}

    # Initial cell sighting (no TAC/PLMN yet, e.g., RRC header only)
    r1 = watchdog_rules.evaluate_rules(
        {"cells": [{"pci": 101, "earfcn": 2000, "t": 1000.0}]},
        base, cooldowns=cooldowns, now_ts=1000.0,
    )
    assert [a["rule"] for a in r1["alerts"]] == ["NEW_CELL"]

    # First SIB1 decode populates TAC and PLMN without false TAC_DRIFT / PLMN_MISMATCH
    r2 = watchdog_rules.evaluate_rules(
        {"cells": [{"pci": 101, "earfcn": 2000, "tac": 4201, "mcc": "310", "mnc": "410", "t": 1010.0}]},
        base, cooldowns=cooldowns, now_ts=1010.0,
    )
    assert r2["alerts"] == []

    # TAC change on known PCI triggers TAC_DRIFT (HIGH)
    r3 = watchdog_rules.evaluate_rules(
        {"cells": [{"pci": 101, "earfcn": 2000, "tac": 9999, "mcc": "310", "mnc": "410", "t": 1020.0}]},
        base, cooldowns=cooldowns, now_ts=1020.0,
    )
    tac_alerts = [a for a in r3["alerts"] if a["rule"] == "TAC_DRIFT"]
    assert len(tac_alerts) == 1
    assert tac_alerts[0]["sev"] == "HIGH"
    assert "4201->9999" in tac_alerts[0]["data"]

    # MNC change on known PCI triggers PLMN_MISMATCH (HIGH)
    r4 = watchdog_rules.evaluate_rules(
        {"cells": [{"pci": 101, "earfcn": 2000, "tac": 9999, "mcc": "310", "mnc": "260", "t": 1030.0}]},
        base, cooldowns=cooldowns, now_ts=1030.0,
    )
    plmn_alerts = [a for a in r4["alerts"] if a["rule"] == "PLMN_MISMATCH"]
    assert len(plmn_alerts) == 1
    assert plmn_alerts[0]["sev"] == "HIGH"
    assert "310-410->310-260" in plmn_alerts[0]["data"]

    # MCC change also triggers PLMN_MISMATCH (HIGH)
    r5 = watchdog_rules.evaluate_rules(
        {"cells": [{"pci": 101, "earfcn": 2000, "tac": 9999, "mcc": "001", "mnc": "260", "t": 1040.0}]},
        base, cooldowns=cooldowns, now_ts=1040.0,
    )
    plmn_alerts2 = [a for a in r5["alerts"] if a["rule"] == "PLMN_MISMATCH"]
    assert len(plmn_alerts2) == 1
    assert plmn_alerts2[0]["sev"] == "HIGH"


def test_legacy_cells_baseline_migration():
    base = {"bssids": {}, "ssid_bss": {}, "cells": {"202:5500": 900.0}}
    cooldowns = {}
    res = watchdog_rules.evaluate_rules(
        {"cells": [{"pci": 202, "earfcn": 2000, "tac": 5501, "t": 1000.0}]},
        base, cooldowns=cooldowns, now_ts=1000.0,
    )
    assert [a["rule"] for a in res["alerts"]] == ["TAC_DRIFT"]
    assert res["alerts"][0]["sev"] == "HIGH"


# ---------------------------------------------------------------------------
# Per-PCI MIB fingerprint rule: CELL_RECONFIG
# ---------------------------------------------------------------------------

def test_alternating_mib_frames_two_pcis_zero_false_cell_reconfig():
    base = watchdog_rules.empty_baseline()
    cooldowns = {}

    mib_a = {"pci": 101, "earfcn": 2000, "dl_bw": "n50", "phich": "one", "sched_br": 0, "siunchanged": None, "part_earfcn": "None"}
    mib_b = {"pci": 202, "earfcn": 2100, "dl_bw": "n100", "phich": "half", "sched_br": 1, "siunchanged": None, "part_earfcn": "None"}

    # Initial capture for both PCIs -> MIB_BASELINE only, zero CELL_RECONFIG
    r1 = watchdog_rules.evaluate_rules({"mib_obs": {"last": mib_a}}, base, cooldowns=cooldowns, now_ts=1000.0)
    r2 = watchdog_rules.evaluate_rules({"mib_obs": {"last": mib_b}}, base, cooldowns=cooldowns, now_ts=1010.0)
    assert [a["rule"] for a in r1["alerts"]] == ["MIB_BASELINE"]
    assert [a["rule"] for a in r2["alerts"]] == ["MIB_BASELINE"]

    # Alternate 6 cycles between PCI 101 and PCI 202 -> ZERO CELL_RECONFIG alerts
    for i in range(6):
        fp = mib_a if i % 2 == 0 else mib_b
        r = watchdog_rules.evaluate_rules(
            {"mib_obs": {"last": fp, "fps": [mib_a, mib_b]}},
            base, cooldowns=cooldowns, now_ts=1020.0 + i * 10,
        )
        assert [a for a in r["alerts"] if a["rule"] == "CELL_RECONFIG"] == []

    # Real MIB change on PCI 101 triggers CELL_RECONFIG (HIGH)
    mib_a_changed = dict(mib_a, dl_bw="n25")
    r_chg = watchdog_rules.evaluate_rules(
        {"mib_obs": {"last": mib_a_changed}}, base, cooldowns=cooldowns, now_ts=1200.0
    )
    reconf = [a for a in r_chg["alerts"] if a["rule"] == "CELL_RECONFIG"]
    assert len(reconf) == 1
    assert reconf[0]["sev"] == "HIGH"
    assert "PCI 101" in reconf[0]["data"]


# ---------------------------------------------------------------------------
# Rolling-median paging rule: PAGING_SPIKE
# ---------------------------------------------------------------------------

def test_sustained_paging_flood_keeps_triggering_without_corrupting_baseline():
    base = watchdog_rules.empty_baseline()
    cooldowns = {}
    cfg = {"paging_multiplier": 5.0, "paging_window_size": 5, "paging_spike_cooldown_s": 60}

    # Build normal baseline: median = 10
    for i, recs in enumerate([10, 12, 9, 10, 11]):
        r = watchdog_rules.evaluate_rules(
            {"paging_obs": {"ts": 1000.0 + i * 10, "recs": recs}},
            base, config=cfg, cooldowns=cooldowns, now_ts=1000.0 + i * 10,
        )
        assert not [a for a in r["alerts"] if a["rule"] == "PAGING_SPIKE"]

    assert base["paging_window"] == [10, 12, 9, 10, 11]

    # Spike 1 at t=1100
    r_s1 = watchdog_rules.evaluate_rules(
        {"paging_obs": {"ts": 1100.0, "recs": 80}},
        base, config=cfg, cooldowns=cooldowns, now_ts=1100.0,
    )
    assert len([a for a in r_s1["alerts"] if a["rule"] == "PAGING_SPIKE"]) == 1
    # Rolling window must NOT be corrupted by the spike value 80
    assert base["paging_window"] == [10, 12, 9, 10, 11]

    # Duplicate ts does not re-trigger or alter window
    r_dup = watchdog_rules.evaluate_rules(
        {"paging_obs": {"ts": 1100.0, "recs": 80}},
        base, config=cfg, cooldowns=cooldowns, now_ts=1200.0,
    )
    assert not [a for a in r_dup["alerts"] if a["rule"] == "PAGING_SPIKE"]

    # Sustained flood cycle 2 after cooldown expires (t=1200) STILL triggers PAGING_SPIKE
    r_s2 = watchdog_rules.evaluate_rules(
        {"paging_obs": {"ts": 1200.0, "recs": 85}},
        base, config=cfg, cooldowns=cooldowns, now_ts=1200.0,
    )
    assert len([a for a in r_s2["alerts"] if a["rule"] == "PAGING_SPIKE"]) == 1
    assert base["paging_window"] == [10, 12, 9, 10, 11]


# ---------------------------------------------------------------------------
# Rolling-median PHY RSSI drop rule: PHY_RSSI_DROP
# ---------------------------------------------------------------------------

def test_phy_rssi_drop_triggers_above_configured_margin():
    base = watchdog_rules.empty_baseline()
    cooldowns = {}
    cfg = {"phy_rssi_drop_db": 12.0, "phy_rssi_window_size": 5, "phy_rssi_drop_cooldown_s": 60}

    # Normal RSSI around -82 dBm
    for i, val in enumerate([-82, -81, -83, -82]):
        r = watchdog_rules.evaluate_rules(
            {"phy_rssi": {"ts": 1000.0 + i * 10, "last_rssi": val}},
            base, config=cfg, cooldowns=cooldowns, now_ts=1000.0 + i * 10,
        )
        assert not [a for a in r["alerts"] if a["rule"] == "PHY_RSSI_DROP"]

    # Small drop (-90 = 8 dB drop) does not trigger
    r_small = watchdog_rules.evaluate_rules(
        {"phy_rssi": {"ts": 1050.0, "last_rssi": -90}},
        base, config=cfg, cooldowns=cooldowns, now_ts=1050.0,
    )
    assert not [a for a in r_small["alerts"] if a["rule"] == "PHY_RSSI_DROP"]

    # Sudden 16 dB drop (-98 vs median -82) triggers PHY_RSSI_DROP (HIGH)
    r_drop = watchdog_rules.evaluate_rules(
        {"phy_rssi": {"ts": 1060.0, "last_rssi": -98}},
        base, config=cfg, cooldowns=cooldowns, now_ts=1060.0,
    )
    drops = [a for a in r_drop["alerts"] if a["rule"] == "PHY_RSSI_DROP"]
    assert len(drops) == 1
    assert drops[0]["sev"] == "HIGH"


# ---------------------------------------------------------------------------
# SIM-gated serving-cell rules: RAT_DOWNGRADE, RSRP_DROP & rules_active
# ---------------------------------------------------------------------------

def test_sim_gated_rules_standby_when_no_sim_and_armed_when_ready():
    base = watchdog_rules.empty_baseline()
    cooldowns = {}

    # 1. No SIM -> STANDBY_NO_SIM; even if bogus rat/rsrp were present, rules stay dormant
    r_nosim = watchdog_rules.evaluate_rules(
        {"lte_state": {"sim": "ABSENT", "rat": "GSM", "rsrp": -120}},
        base, cooldowns=cooldowns, now_ts=1000.0,
    )
    assert "RAT_DOWNGRADE:STANDBY_NO_SIM" in r_nosim["rules_active"]
    assert "RSRP_DROP:STANDBY_NO_SIM" in r_nosim["rules_active"]
    assert not [a for a in r_nosim["alerts"] if a["rule"] in ("RAT_DOWNGRADE", "RSRP_DROP")]

    # 2. SIM READY but no real modem telemetry (ZERO-MOCK: null fields) -> STANDBY_NO_TELEMETRY
    r_notel = watchdog_rules.evaluate_rules(
        {"lte_state": {"sim": "READY", "rat": None, "rsrp": None}},
        base, cooldowns=cooldowns, now_ts=1010.0,
    )
    assert "RAT_DOWNGRADE:STANDBY_NO_TELEMETRY" in r_notel["rules_active"]
    assert "RSRP_DROP:STANDBY_NO_TELEMETRY" in r_notel["rules_active"]

    # 3. SIM READY + real LTE telemetry -> armed; seed baseline LTE & -85 dBm
    r_seed = watchdog_rules.evaluate_rules(
        {"lte_state": {"sim": "READY", "rat": "LTE", "rsrp": -85}},
        base, cooldowns=cooldowns, now_ts=1020.0,
    )
    assert "RAT_DOWNGRADE" in r_seed["rules_active"]
    assert "RSRP_DROP" in r_seed["rules_active"]
    assert not [a for a in r_seed["alerts"] if a["rule"] in ("RAT_DOWNGRADE", "RSRP_DROP")]

    # 4. Downgrade to GSM + 20 dB RSRP drop -> both alerts fire (HIGH)
    r_alert = watchdog_rules.evaluate_rules(
        {"lte_state": {"sim": "READY", "rat": "GSM", "rsrp": -105}},
        base, cooldowns=cooldowns, now_ts=1030.0,
    )
    rules = {a["rule"]: a for a in r_alert["alerts"]}
    assert "RAT_DOWNGRADE" in rules and rules["RAT_DOWNGRADE"]["sev"] == "HIGH"
    assert "RSRP_DROP" in rules and rules["RSRP_DROP"]["sev"] == "HIGH"


# ---------------------------------------------------------------------------
# Threshold config loading & safe defaults
# ---------------------------------------------------------------------------

def test_load_config_valid_missing_and_invalid(tmp_path):
    # Missing file -> defaults
    cfg_missing = watchdog_rules.load_config(str(tmp_path / "does_not_exist.json"))
    assert cfg_missing == watchdog_rules.DEFAULT_CONFIG

    # Malformed JSON -> defaults
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not valid json")
    assert watchdog_rules.load_config(str(bad_json)) == watchdog_rules.DEFAULT_CONFIG

    # Partial valid + invalid types/bounds -> valid overrides applied, invalid ignored
    mixed = tmp_path / "mixed.json"
    mixed.write_text(json.dumps({
        "phy_rssi_drop_db": 10.5,
        "paging_multiplier": 3.0,
        "open_cipher_cooldown_s": 120,
        "paging_window_size": -5,           # out of range -> ignored
        "rsrp_drop_db": True,               # bool -> ignored
        "evil_twin_mhz_delta": "fast",      # string -> ignored
        "unknown_setting": 42,              # unknown -> ignored
    }))
    cfg = watchdog_rules.load_config(str(mixed))
    assert cfg["phy_rssi_drop_db"] == 10.5
    assert cfg["paging_multiplier"] == 3.0
    assert cfg["open_cipher_cooldown_s"] == 120
    assert cfg["paging_window_size"] == watchdog_rules.DEFAULT_CONFIG["paging_window_size"]
    assert cfg["rsrp_drop_db"] == watchdog_rules.DEFAULT_CONFIG["rsrp_drop_db"]
    assert cfg["evil_twin_mhz_delta"] == watchdog_rules.DEFAULT_CONFIG["evil_twin_mhz_delta"]


# ---------------------------------------------------------------------------
# End-to-end rf_watchdog.run_cycle integration + baseline reset + latency
# ---------------------------------------------------------------------------

def test_rf_watchdog_run_cycle_integration_and_reset(tmp_path):
    db_path = str(tmp_path / "rf.db")
    con = sqlite3.connect(db_path)
    con.executescript("""
        CREATE TABLE wifi(bssid TEXT,ssid TEXT,chan INTEGER,mhz INTEGER,rssi INTEGER,
          cipher TEXT,vendor TEXT,first REAL,last REAL,PRIMARY KEY(bssid));
        CREATE TABLE events(ts REAL,src TEXT,kind TEXT,data TEXT);
        CREATE TABLE watch(key TEXT,ts REAL);
        INSERT INTO wifi VALUES('aa:bb:cc:00:00:01','OpenCafe',6,2437,-55,'OPEN','',1000,1000);
        INSERT INTO wifi VALUES('aa:bb:cc:00:00:02','FallbackAP',1,2412,-60,'?','',1000,1000);
    """)
    con.commit()
    con.close()

    state_p = tmp_path / "deck_state.json"
    lte_p = tmp_path / "lte_state.json"
    mib_p = tmp_path / "mib_obs.json"
    pag_p = tmp_path / "paging_obs.json"
    phy_p = tmp_path / "phy_rssi.json"
    rst_p = tmp_path / "wd_reset"
    base_p = tmp_path / "watchdog.json"
    out_p = tmp_path / "watchdog_state.json"
    cfg_p = tmp_path / "watchdog_config.json"

    state_p.write_text(json.dumps({"wifi": "LIVE"}))
    lte_p.write_text(json.dumps({
        "sim": "ABSENT",
        "cells": [{"pci": 303, "earfcn": 2000, "tac": 100, "mcc": "310", "mnc": "410", "t": 1000.0}],
    }))
    mib_p.write_text(json.dumps({"last": {"pci": 303, "earfcn": 2000, "dl_bw": "n50", "phich": "one", "part_earfcn": "None"}}))
    pag_p.write_text(json.dumps({"ts": 1000.0, "recs": 10}))
    phy_p.write_text(json.dumps({"ts": 1000.0, "last_rssi": -80}))
    cfg_p.write_text(json.dumps({"phy_rssi_drop_db": 10.0}))

    pushed = []
    def fake_push(entity, state, attrs):
        pushed.append((entity, state, attrs))

    base = watchdog_rules.empty_baseline()
    alerts = []
    cooldowns = {}

    t0 = time.monotonic()
    base, alerts, out_doc = rf_watchdog.run_cycle(
        base, alerts, cooldowns,
        db_path=db_path,
        state_path=str(state_p),
        lte_state_path=str(lte_p),
        mib_obs_path=str(mib_p),
        paging_obs_path=str(pag_p),
        phy_rssi_path=str(phy_p),
        reset_flag_path=str(rst_p),
        base_path=str(base_p),
        out_path=str(out_p),
        config_path=str(cfg_p),
        now_ts=1000.0,
        now_iso="2026-12-17T08:00:00-0800",
        push_fn=fake_push,
        heartbeat_counter=1,
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0  # Well under 10s CYCLE budget

    # Backward-compatible watchdog_state.json schema
    written_out = json.loads(out_p.read_text())
    for key in ("ts", "watch", "rules_active", "alerts", "baseline_bssids"):
        assert key in written_out
    assert written_out["watch"] == "LIVE"
    assert written_out["baseline_bssids"] == 2
    assert "RAT_DOWNGRADE:STANDBY_NO_SIM" in written_out["rules_active"]
    assert "OPEN_CIPHER" in written_out["rules_active"]

    # OPEN_CIPHER alert emitted and pushed to HA; "?" skipped
    oc = [a for a in written_out["alerts"] if a["rule"] == "OPEN_CIPHER"]
    assert len(oc) == 1
    assert "OpenCafe" in oc[0]["data"]
    assert any(ent == "sensor.rfdeck_alert" and st == "OPEN_CIPHER" for ent, st, _ in pushed)

    # Trigger operator baseline reset via wd_reset
    rst_p.write_text("1010.0")
    base, alerts, out_doc2 = rf_watchdog.run_cycle(
        base, alerts, cooldowns,
        db_path=db_path,
        state_path=str(state_p),
        lte_state_path=str(lte_p),
        mib_obs_path=str(mib_p),
        paging_obs_path=str(pag_p),
        phy_rssi_path=str(phy_p),
        reset_flag_path=str(rst_p),
        base_path=str(base_p),
        out_path=str(out_p),
        config_path=str(cfg_p),
        now_ts=1010.0,
        now_iso="2026-12-17T08:00:10-0800",
        push_fn=fake_push,
        heartbeat_counter=2,
    )
    assert not rst_p.exists()
    assert any(a["rule"] == "BASELINE" for a in out_doc2["alerts"])
