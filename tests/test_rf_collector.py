#!/usr/bin/env python3
"""Unit tests for deck/rf_collector.py wpa_supplicant parsing, loop state, and rssi_hist pruning."""

import json
import os
import sys
import time

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import rf_collector  # noqa: E402


@pytest.fixture
def rf_db(tmp_path, monkeypatch):
    db_path = str(tmp_path / "rf.db")
    monkeypatch.setattr(rf_collector, "DB", db_path)
    monkeypatch.setattr(rf_collector, "HIST_T", {})
    conn = rf_collector.db_init()
    yield conn
    conn.close()


def test_wifi_poll_parses_standard_5col_and_spaces(rf_db, monkeypatch):
    scan_out = "\n".join([
        "bssid / frequency / signal level / flags / ssid",
        "aa:bb:cc:11:22:33\t2437\t-52\t[WPA2-PSK-CCMP][ESS]\tMy Home WiFi",
        "11:22:33:44:55:66\t5180\t-67\t[WPA2-PSK-CCMP][ESS]\tCorp 5G Guest",
        "de:ad:be:ef:00:01\t2484\t-75\t\tOpen Cafe",
    ])
    monkeypatch.setattr(rf_collector, "wpa", lambda cmd: scan_out)
    oui = {"AABBCC": "Acme Corp"}
    st = {"cycles": 1}

    rf_collector.wifi_poll(rf_db, oui, st)

    assert st["wifi"] == "LIVE"
    assert st["wifi_networks"] == 3
    assert st["wifi_5ghz_seen"] is True
    assert "wifi_src" not in st

    rows = {
        r[0]: r
        for r in rf_db.execute(
            "SELECT bssid, ssid, chan, mhz, rssi, cipher, vendor FROM wifi"
        ).fetchall()
    }
    assert rows["aa:bb:cc:11:22:33"] == (
        "aa:bb:cc:11:22:33",
        "My Home WiFi",
        6,
        2437,
        -52,
        "[WPA2-PSK-CCMP][ESS]",
        "Acme Corp",
    )
    assert rows["11:22:33:44:55:66"] == (
        "11:22:33:44:55:66",
        "Corp 5G Guest",
        36,
        5180,
        -67,
        "[WPA2-PSK-CCMP][ESS]",
        "",
    )
    assert rows["de:ad:be:ef:00:01"] == (
        "de:ad:be:ef:00:01",
        "Open Cafe",
        14,
        2484,
        -75,
        "?",
        "",
    )

    events = rf_db.execute("SELECT src, kind, data FROM events").fetchall()
    assert len(events) == 3

    # Second scan updates existing BSS and records rssi_hist
    scan_out_2 = "\n".join([
        "bssid / frequency / signal level / flags / ssid",
        "aa:bb:cc:11:22:33\t2437\t-48\t[WPA2-PSK-CCMP][ESS]\tMy Home WiFi",
    ])
    monkeypatch.setattr(rf_collector, "wpa", lambda cmd: scan_out_2)
    rf_collector.wifi_poll(rf_db, oui, st)

    updated = rf_db.execute(
        "SELECT rssi, cipher FROM wifi WHERE bssid='aa:bb:cc:11:22:33'"
    ).fetchone()
    assert updated == (-48, "[WPA2-PSK-CCMP][ESS]")
    hist = rf_db.execute("SELECT key, v FROM rssi_hist").fetchall()
    assert hist == [("w:aa:bb:cc:11:22:33", -48.0)]


def test_wifi_poll_hidden_ssids_4col_and_trailing_tab(rf_db, monkeypatch):
    scan_out = "\n".join([
        "bssid / frequency / signal level / flags / ssid",
        "aa:00:00:00:00:01\t2412\t-61\t[WPA2-PSK-CCMP][ESS]",
        "aa:00:00:00:00:02\t2462\t-64\t[ESS]\t",
        "aa:00:00:00:00:03\t2417\t-70\t[ESS]\t   ",
    ])
    monkeypatch.setattr(rf_collector, "wpa", lambda cmd: scan_out)
    st = {"cycles": 1}

    rf_collector.wifi_poll(rf_db, {}, st)

    assert st["wifi"] == "LIVE"
    assert st["wifi_networks"] == 3
    rows = {
        r[0]: (r[1], r[2], r[3])
        for r in rf_db.execute("SELECT bssid, ssid, rssi, cipher FROM wifi").fetchall()
    }
    assert rows["aa:00:00:00:00:01"] == ("<hidden>", -61, "[WPA2-PSK-CCMP][ESS]")
    assert rows["aa:00:00:00:00:02"] == ("<hidden>", -64, "[ESS]")
    assert rows["aa:00:00:00:00:03"] == ("<hidden>", -70, "[ESS]")


def test_wifi_poll_skips_malformed_numeric_fields(rf_db, monkeypatch):
    scan_out = "\n".join([
        "bssid / frequency / signal level / flags / ssid",
        "bb:00:00:00:00:01\tbad_freq\t-55\t[ESS]\tBadFreq",
        "bb:00:00:00:00:02\t2412\t[WPA2]\t[ESS]\tBadSig",
        "bb:00:00:00:00:03\t2412\t-50",  # fewer than 4 columns
        "bb:00:00:00:00:04\t2437\t-58\t[WPA2-PSK-CCMP][ESS]\tValidNet",
    ])
    monkeypatch.setattr(rf_collector, "wpa", lambda cmd: scan_out)
    st = {"cycles": 1}

    rf_collector.wifi_poll(rf_db, {}, st)

    assert st["wifi"] == "LIVE"
    assert st["wifi_networks"] == 1
    rows = rf_db.execute("SELECT bssid, ssid, rssi FROM wifi").fetchall()
    assert rows == [("bb:00:00:00:00:04", "ValidNet", -58)]


def test_sdr_dedup_persists_and_resets_on_unplug(rf_db, tmp_path, monkeypatch):
    usb_root = tmp_path / "usb"
    dev_dir = usb_root / "1-1"
    dev_dir.mkdir(parents=True)
    vendor_file = dev_dir / "idVendor"
    product_file = dev_dir / "idProduct"
    vendor_file.write_text("0bda\n")
    product_file.write_text("2838\n")

    present = {"attached": True}

    def fake_glob(pattern):
        if "idVendor" in pattern:
            return [str(vendor_file)] if present["attached"] else []
        return []

    monkeypatch.setattr(rf_collector.glob, "glob", fake_glob)
    monkeypatch.setattr(rf_collector, "wpa", lambda cmd: "ERR no sock")
    monkeypatch.setattr(rf_collector, "dumpsys_bss", lambda: [])
    monkeypatch.setattr(rf_collector, "LTE_STATE", str(tmp_path / "missing_lte.json"))
    monkeypatch.setattr(rf_collector, "SIDE", str(tmp_path / "missing_side.json"))

    out_path = str(tmp_path / "deck_state.json")
    persist = {"cycles": 0}

    # Cycle 1: dongle attached -> logs once
    st1 = rf_collector.collect_once(rf_db, {}, persist)
    rf_collector.write_state(st1, out_path)
    assert st1["cycles"] == 1
    assert st1["rtl_sdr"] == "PRESENT_NO_KERNEL_DRIVER"
    assert persist.get("_sdr_0bda:2838") is True

    # Serialized JSON must exclude internal _-prefixed keys
    written = json.loads(open(out_path).read())
    assert written["cycles"] == 1
    assert written["rtl_sdr"] == "PRESENT_NO_KERNEL_DRIVER"
    assert not any(k.startswith("_") for k in written)

    # Cycle 2: dongle still attached -> no duplicate event
    st2 = rf_collector.collect_once(rf_db, {}, persist)
    assert st2["cycles"] == 2
    assert rf_db.execute("SELECT COUNT(*) FROM events WHERE kind='rtl_sdr_present'").fetchone()[0] == 1

    # Cycle 3: dongle unplugged -> clears stale _sdr_ marker
    present["attached"] = False
    st3 = rf_collector.collect_once(rf_db, {}, persist)
    assert st3["cycles"] == 3
    assert st3["rtl_sdr"] == "STANDBY_NOT_PRESENT"
    assert "_sdr_0bda:2838" not in persist

    # Cycle 4: dongle re-plugged -> logs a fresh event
    present["attached"] = True
    st4 = rf_collector.collect_once(rf_db, {}, persist)
    assert st4["cycles"] == 4
    assert st4["rtl_sdr"] == "PRESENT_NO_KERNEL_DRIVER"
    assert rf_db.execute("SELECT COUNT(*) FROM events WHERE kind='rtl_sdr_present'").fetchone()[0] == 2


@pytest.mark.parametrize("branch", ["wpa", "dumpsys"])
def test_rssi_hist_pruned_on_cycle_600_both_branches(rf_db, monkeypatch, branch):
    now = 1_700_000_000.0
    old_ts = now - (8 * 86400)
    fresh_ts = now - (2 * 86400)
    rf_db.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("w:old", old_ts, -80.0))
    rf_db.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("w:fresh", fresh_ts, -55.0))
    rf_db.commit()

    monkeypatch.setattr(rf_collector.time, "time", lambda: now)
    if branch == "wpa":
        scan_out = "\n".join([
            "bssid / frequency / signal level / flags / ssid",
            "cc:00:00:00:00:01\t2412\t-60\t[ESS]\tTestNet",
        ])
        monkeypatch.setattr(rf_collector, "wpa", lambda cmd: scan_out)
    else:
        monkeypatch.setattr(rf_collector, "wpa", lambda cmd: "ERR ctrl")
        monkeypatch.setattr(
            rf_collector,
            "dumpsys_bss",
            lambda: [("cc:00:00:00:00:01", 2412, -60, "TestNet")],
        )

    # Cycle 599 should NOT prune
    rf_collector.wifi_poll(rf_db, {}, {"cycles": 599})
    keys_599 = {r[0] for r in rf_db.execute("SELECT key FROM rssi_hist").fetchall()}
    assert "w:old" in keys_599
    assert "w:fresh" in keys_599

    # Cycle 600 SHOULD prune entries older than 7 days
    rf_collector.wifi_poll(rf_db, {}, {"cycles": 600})
    keys_600 = {r[0] for r in rf_db.execute("SELECT key FROM rssi_hist").fetchall()}
    assert "w:old" not in keys_600
    assert "w:fresh" in keys_600


def test_switching_wifi_branches_leaves_no_stale_keys(rf_db, tmp_path, monkeypatch):
    monkeypatch.setattr(rf_collector.glob, "glob", lambda pattern: [])
    monkeypatch.setattr(rf_collector, "LTE_STATE", str(tmp_path / "missing_lte.json"))
    monkeypatch.setattr(rf_collector, "SIDE", str(tmp_path / "missing_side.json"))
    out_path = str(tmp_path / "deck_state.json")
    persist = {"cycles": 0}

    # Iteration 1: dumpsys fallback
    monkeypatch.setattr(rf_collector, "wpa", lambda cmd: "ERR ctrl")
    monkeypatch.setattr(
        rf_collector,
        "dumpsys_bss",
        lambda: [("dd:00:00:00:00:01", 2412, -60, "FallbackNet")],
    )
    st1 = rf_collector.collect_once(rf_db, {}, persist)
    rf_collector.write_state(st1, out_path)
    pub1 = json.loads(open(out_path).read())
    assert pub1["wifi"] == "LIVE"
    assert pub1["wifi_src"] == "dumpsys"
    assert pub1["wifi_networks"] == 1
    assert "wifi_5ghz_seen" not in pub1

    # Iteration 2: wpa_supplicant recovers -> no stale wifi_src
    scan_out = "\n".join([
        "bssid / frequency / signal level / flags / ssid",
        "dd:00:00:00:00:02\t5180\t-55\t[WPA2-PSK-CCMP][ESS]\tPrimaryNet",
    ])
    monkeypatch.setattr(rf_collector, "wpa", lambda cmd: scan_out)
    st2 = rf_collector.collect_once(rf_db, {}, persist)
    rf_collector.write_state(st2, out_path)
    pub2 = json.loads(open(out_path).read())
    assert pub2["wifi"] == "LIVE"
    assert pub2["wifi_networks"] == 1
    assert pub2["wifi_5ghz_seen"] is True
    assert "wifi_src" not in pub2

    # Iteration 3: both unavailable -> standby with no stale wifi_networks/wifi_src/wifi_5ghz_seen
    monkeypatch.setattr(rf_collector, "wpa", lambda cmd: "ERR offline")
    monkeypatch.setattr(rf_collector, "dumpsys_bss", lambda: [])
    st3 = rf_collector.collect_once(rf_db, {}, persist)
    rf_collector.write_state(st3, out_path)
    pub3 = json.loads(open(out_path).read())
    assert pub3["wifi"].startswith("STANDBY_CTRL_")
    assert "wifi_networks" not in pub3
    assert "wifi_src" not in pub3
    assert "wifi_5ghz_seen" not in pub3
