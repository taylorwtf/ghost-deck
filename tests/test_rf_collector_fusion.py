import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deck"))
import rf_collector


@pytest.fixture()
def isolated_collector(tmp_path, monkeypatch):
    db_path = tmp_path / "rf.db"
    side_path = tmp_path / "rf_state.json"
    ble_path = tmp_path / "ble_state.json"
    lte_path = tmp_path / "lte_state.json"

    monkeypatch.setattr(rf_collector, "DB", str(db_path))
    monkeypatch.setattr(rf_collector, "SIDE", str(side_path))
    monkeypatch.setattr(rf_collector, "BLE_FEED", str(ble_path))
    monkeypatch.setattr(rf_collector, "LTE_STATE", str(lte_path))
    monkeypatch.setattr(rf_collector, "_SIDE_CACHE", {})

    db = rf_collector.db_init()
    try:
        yield {
            "db": db,
            "db_path": db_path,
            "side_path": side_path,
            "ble_path": ble_path,
            "lte_path": lte_path,
        }
    finally:
        db.close()


def test_db_init_creates_ble_table_schema(isolated_collector):
    db = isolated_collector["db"]
    cols = [
        (r[1], r[2], r[5])
        for r in db.execute("PRAGMA table_info(ble)").fetchall()
    ]
    assert cols == [
        ("addr", "TEXT", 1),
        ("name", "TEXT", 0),
        ("rssi", "INTEGER", 0),
        ("first", "REAL", 0),
        ("last", "REAL", 0),
        ("src", "TEXT", 0),
    ]


def test_gnss_poll_empty_table_reports_standby_no_fix(isolated_collector):
    db = isolated_collector["db"]
    st = {}
    rf_collector.gnss_poll(db, st, now=1_700_000_000.0)
    assert st["gnss"] == "STANDBY_NO_FIX"
    assert st["gnss_fix"] is None


def test_gnss_poll_live_fix_populates_exact_fields(isolated_collector):
    db = isolated_collector["db"]
    now = 1_700_000_100.0
    fix_ts = now - 12.5
    db.execute(
        "INSERT INTO gnss(ts, lat, lon, alt, sats, cn0) VALUES(?,?,?,?,?,?)",
        (fix_ts, 37.7749, -122.4194, 15.2, None, None),
    )
    db.commit()

    st = {}
    rf_collector.gnss_poll(db, st, now=now)
    assert st["gnss"] == "LIVE"
    assert st["gnss_fix"] == {
        "ts": fix_ts,
        "lat": 37.7749,
        "lon": -122.4194,
        "alt": 15.2,
        "sats": None,
        "cn0": None,
        "age_s": 12.5,
    }


def test_gnss_poll_stale_fix_reports_standby_stale_fix(isolated_collector):
    db = isolated_collector["db"]
    now = 1_700_000_500.0
    db.execute(
        "INSERT INTO gnss(ts, lat, lon, alt, sats, cn0) VALUES(?,?,?,?,?,?)",
        (now - 121.0, 37.7749, -122.4194, 10.0, 8, 32.5),
    )
    db.commit()

    st = {}
    rf_collector.gnss_poll(db, st, now=now)
    assert st["gnss"] == "STANDBY_STALE_FIX"
    assert st["gnss_fix"] is None


def test_gnss_poll_respects_custom_freshness_and_ignores_incomplete_rows(isolated_collector):
    db = isolated_collector["db"]
    now = 1_700_000_500.0
    db.execute(
        "INSERT INTO gnss(ts, lat, lon, alt, sats, cn0) VALUES(?,?,?,?,?,?)",
        (now - 45.0, 34.0522, -118.2437, 89.0, 9, 29.0),
    )
    # Newer row with NULL coordinates must not shadow valid fix
    db.execute(
        "INSERT INTO gnss(ts, lat, lon, alt, sats, cn0) VALUES(?,?,?,?,?,?)",
        (now - 5.0, None, None, None, None, None),
    )
    db.commit()

    st_live = {}
    rf_collector.gnss_poll(db, st_live, now=now, fresh_s=60)
    assert st_live["gnss"] == "LIVE"
    assert st_live["gnss_fix"]["lat"] == 34.0522
    assert st_live["gnss_fix"]["lon"] == -118.2437

    st_stale = {}
    rf_collector.gnss_poll(db, st_stale, now=now, fresh_s=30)
    assert st_stale["gnss"] == "STANDBY_STALE_FIX"
    assert st_stale["gnss_fix"] is None


def test_ble_poll_standby_when_absent(isolated_collector):
    db = isolated_collector["db"]
    st = {}
    rf_collector.ble_poll(db, st, now=1_700_000_000.0)
    assert st["ble"] == "STANDBY_STACK_LOCKED"
    assert st["ble_devices"] == 0


def test_ble_poll_json_feed_live_and_expiry(isolated_collector):
    db = isolated_collector["db"]
    ble_path = isolated_collector["ble_path"]
    now = 1_700_000_200.0

    payload = {
        "ts": now - 5.0,
        "devices": [
            {"addr": "aa:bb:cc:dd:ee:01", "name": "Tracker-1", "rssi": -61},
            {"addr": "AA:BB:CC:DD:EE:02", "name": None, "rssi": -78},
            {"addr": "", "name": "Invalid", "rssi": -50},
        ],
    }
    ble_path.write_text(json.dumps(payload), encoding="utf-8")

    st = {}
    rf_collector.ble_poll(db, st, now=now)
    assert st["ble"] == "LIVE"
    assert st["ble_devices"] == 2

    rows = db.execute("SELECT addr, name, rssi, first, last, src FROM ble ORDER BY addr").fetchall()
    assert rows == [
        ("AA:BB:CC:DD:EE:01", "Tracker-1", -61, now - 5.0, now - 5.0, "ble_poll"),
        ("AA:BB:CC:DD:EE:02", None, -78, now - 5.0, now - 5.0, "ble_poll"),
    ]

    # Removing feed and advancing time past freshness window returns to STANDBY
    ble_path.unlink()
    st_expired = {}
    rf_collector.ble_poll(db, st_expired, now=now + 130.0)
    assert st_expired["ble"] == "STANDBY_STACK_LOCKED"
    assert st_expired["ble_devices"] == 0


def test_ble_poll_jsonl_feed_upserts_and_rejects_symlink(isolated_collector, tmp_path):
    db = isolated_collector["db"]
    ble_path = isolated_collector["ble_path"]
    now = 1_700_000_300.0

    lines = [
        json.dumps({"addr": "11:22:33:44:55:66", "name": "BeaconA", "rssi": -70, "ts": now - 20.0}),
        "not valid json",
        json.dumps({"addr": "11:22:33:44:55:66", "rssi": -64, "ts": now - 4.0}),
    ]
    ble_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    st = {}
    rf_collector.ble_poll(db, st, now=now)
    assert st["ble"] == "LIVE"
    assert st["ble_devices"] == 1

    row = db.execute("SELECT addr, name, rssi, first, last, src FROM ble").fetchone()
    assert row == ("11:22:33:44:55:66", "BeaconA", -64, now - 20.0, now - 4.0, "ble_poll")

    # Symlinked BLE feed must be ignored
    real_target = tmp_path / "outside.json"
    real_target.write_text(
        json.dumps([{"addr": "99:88:77:66:55:44", "rssi": -55, "ts": now - 1.0}]),
        encoding="utf-8",
    )
    ble_path.unlink()
    os.symlink(real_target, ble_path)

    st_sym = {}
    rf_collector.ble_poll(db, st_sym, now=now)
    assert st_sym["ble_devices"] == 1
    assert db.execute("SELECT COUNT(*) FROM ble WHERE addr='99:88:77:66:55:44'").fetchone()[0] == 0


def test_lte_poll_dedups_unchanged_sidecar_cells(isolated_collector):
    db = isolated_collector["db"]
    side_path = isolated_collector["side_path"]

    payload = {
        "sim": "READY",
        "cells": [{"pci": 367, "earfcn": 2000, "rsrp": -88}],
    }
    side_path.write_text(json.dumps(payload), encoding="utf-8")

    for _ in range(10):
        st = {}
        rf_collector.lte_poll(db, st)

    assert db.execute("SELECT COUNT(*) FROM cells").fetchone()[0] == 1

    # Touching the file without changing content still produces no duplicate
    os.utime(side_path, None)
    rf_collector.lte_poll(db, {})
    assert db.execute("SELECT COUNT(*) FROM cells").fetchone()[0] == 1

    # Changing cell payload inserts a second row
    payload["cells"][0]["rsrp"] = -82
    side_path.write_text(json.dumps(payload), encoding="utf-8")
    rf_collector.lte_poll(db, {})
    assert db.execute("SELECT COUNT(*) FROM cells").fetchone()[0] == 2


def test_lte_poll_skips_cells_insert_when_cells_absent_or_empty(isolated_collector):
    db = isolated_collector["db"]
    side_path = isolated_collector["side_path"]

    side_path.write_text(json.dumps({"sim": "ABSENT", "cells": []}), encoding="utf-8")
    rf_collector.lte_poll(db, {})
    assert db.execute("SELECT COUNT(*) FROM cells").fetchone()[0] == 0


def test_sidecar_routes_gnss_and_ble_into_tables(isolated_collector):
    db = isolated_collector["db"]
    side_path = isolated_collector["side_path"]
    now = time.time()

    sidecar = {
        "ts": now - 2.0,
        "sim": "READY",
        "cells": [{"pci": 208, "earfcn": 2000}],
        "gnss": {
            "ts": now - 2.0,
            "lat": 51.5074,
            "lon": -0.1278,
            "alt": 24.0,
            "sats": 11,
            "cn0": 35.4,
        },
        "ble": [
            {"addr": "de:ad:be:ef:00:01", "name": "SidecarTag", "rssi": -59, "ts": now - 2.0}
        ],
    }
    side_path.write_text(json.dumps(sidecar), encoding="utf-8")

    st = {}
    rf_collector.lte_poll(db, st)
    rf_collector.ble_poll(db, st, now=now)
    rf_collector.gnss_poll(db, st, now=now)

    # Cells row stored as canonical list without raw gnss/ble blobs
    cell_rows = db.execute("SELECT sim, data FROM cells").fetchall()
    assert len(cell_rows) == 1
    assert cell_rows[0][0] == "READY"
    stored_cell_json = json.loads(cell_rows[0][1])
    assert stored_cell_json == [{"pci": 208, "earfcn": 2000}]
    assert "gnss" not in cell_rows[0][1]
    assert "ble" not in cell_rows[0][1]

    # GNSS routed and live
    assert st["gnss"] == "LIVE"
    assert st["gnss_fix"]["lat"] == 51.5074
    assert st["gnss_fix"]["lon"] == -0.1278
    assert st["gnss_fix"]["sats"] == 11
    assert st["gnss_fix"]["cn0"] == 35.4

    # BLE routed and live
    assert st["ble"] == "LIVE"
    assert st["ble_devices"] == 1
    ble_row = db.execute("SELECT addr, name, rssi, src FROM ble").fetchone()
    assert ble_row == ("DE:AD:BE:EF:00:01", "SidecarTag", -59, "sidecar")
