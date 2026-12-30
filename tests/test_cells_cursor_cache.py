#!/usr/bin/env python3
"""Regression and parity tests for the shared incremental cells cursor cache."""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import tracemalloc
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _init_db(db_path, with_node_id=False):
    conn = sqlite3.connect(db_path)
    if with_node_id:
        cells_ddl = (
            "CREATE TABLE IF NOT EXISTS cells("
            "ts REAL, sim TEXT, data TEXT, "
            "node_id TEXT NOT NULL DEFAULT 'deck-local')"
        )
        phy_ddl = (
            "CREATE TABLE IF NOT EXISTS phy("
            "ts REAL, rssi INTEGER, "
            "node_id TEXT NOT NULL DEFAULT 'deck-local')"
        )
        mib_ddl = (
            "CREATE TABLE IF NOT EXISTS mib("
            "ts REAL, json TEXT, "
            "node_id TEXT NOT NULL DEFAULT 'deck-local')"
        )
    else:
        cells_ddl = "CREATE TABLE IF NOT EXISTS cells(ts REAL, sim TEXT, data TEXT)"
        phy_ddl = "CREATE TABLE IF NOT EXISTS phy(ts REAL, rssi INTEGER)"
        mib_ddl = "CREATE TABLE IF NOT EXISTS mib(ts REAL, json TEXT)"

    conn.executescript(
        f"""
        CREATE TABLE IF NOT EXISTS wifi(
            bssid TEXT, ssid TEXT, chan INTEGER, mhz INTEGER, rssi INTEGER,
            cipher TEXT, vendor TEXT, first REAL, last REAL, PRIMARY KEY(bssid)
        );
        {cells_ddl};
        {mib_ddl};
        {phy_ddl};
        CREATE TABLE IF NOT EXISTS events(ts REAL, src TEXT, kind TEXT, data TEXT);
        CREATE TABLE IF NOT EXISTS rssi_hist(key TEXT, ts REAL, v REAL);
        CREATE TABLE IF NOT EXISTS watch(key TEXT, ts REAL);
        CREATE TABLE IF NOT EXISTS notes(key TEXT, txt TEXT);
        CREATE TABLE IF NOT EXISTS gnss(ts REAL, lat REAL, lon REAL, alt REAL, sats INTEGER, cn0 REAL);
        """
    )
    conn.commit()
    return conn


def _ref_lte_truth(conn, now, hours=24):
    bucket_s = 600
    win_s = max(bucket_s, hours * 3600)
    bucket_count = max(1, int(round(win_s / bucket_s)))
    t0 = now - win_s
    rows = conn.execute("SELECT ts, sim, data FROM cells WHERE ts > ? ORDER BY ts", (t0,)).fetchall()
    per = {}
    sim = None
    sim_ts = None
    for ts, s_, data in rows:
        ts_f = float(ts)
        if s_:
            sim = s_
            sim_ts = ts_f
        b = int((ts_f - t0) // bucket_s)
        if b < 0:
            b = 0
        elif b >= bucket_count:
            b = bucket_count - 1
        for r in deck_server._parse_cells_payload(data):
            pci = r.get("pci")
            earfcn = r.get("earfcn")
            k = (pci, earfcn)
            e = per.get(k)
            if e is None:
                e = {"pci": pci, "earfcn": earfcn, "hits": [], "buckets": set()}
                per[k] = e
            e["hits"].append(ts_f)
            e["buckets"].add(b)
    ordered = sorted(
        per.items(),
        key=lambda kv: (
            -len(kv[1]["hits"]),
            -kv[1]["hits"][-1],
            kv[1]["pci"] is None,
            str(kv[1]["pci"]),
            kv[1]["earfcn"] is None,
            str(kv[1]["earfcn"]),
        ),
    )
    cells = []
    for _, e in ordered[:10]:
        cells.append({
            "pci": e["pci"],
            "earfcn": e["earfcn"],
            "n": len(e["hits"]),
            "first": e["hits"][0],
            "last": e["hits"][-1],
            "bucket_runs": deck_server._compress_bucket_runs(e["buckets"]),
            "active_buckets": len(e["buckets"]),
        })
    mib = conn.execute("SELECT ts, json FROM mib ORDER BY ts DESC LIMIT 1").fetchone()
    return {
        "hours": hours,
        "bucket_s": bucket_s,
        "bucket_count": bucket_count,
        "window_start": t0,
        "window_end": now,
        "cells": cells,
        "total_cells": len(per),
        "sim": sim,
        "sim_ts": sim_ts,
        "mib": json.loads(mib[1]) if mib else None,
        "mib_ts": mib[0] if mib else None,
    }


def _ref_hist_cellcounts(conn, now, node_id=None, local_nid="deck-local"):
    import collections

    seen_hours = collections.defaultdict(set)
    has_nid = deck_server.table_has_column(conn, "cells", "node_id")
    if node_id is not None and has_nid:
        cur = conn.execute(
            "SELECT ts, sim, data FROM cells WHERE node_id = ? AND ts > ?",
            (node_id, now - 86400),
        )
    elif node_id is not None and node_id != local_nid:
        cur = ()
    else:
        cur = conn.execute(
            "SELECT ts, sim, data FROM cells WHERE ts > ?",
            (now - 86400,),
        )
    for ts, _sim, data in cur:
        lst = deck_server._parse_cells_payload(data)
        if not lst:
            continue
        hb = int(ts // 3600) * 3600
        for r in lst:
            seen_hours[hb].add((r.get("pci"), r.get("earfcn")))
    return [[h, len(v)] for h, v in sorted(seen_hours.items())]


def _ref_field_lte(conn, now):
    mins = 1440
    t0 = now - mins * 60
    rows = {}
    for k, mi, v in conn.execute(
        "SELECT key, CAST((ts - ?) / 60 AS INTEGER) AS mi, MAX(v) "
        "FROM rssi_hist WHERE ts >= ? AND ts < ? AND v IS NOT NULL AND typeof(v) IN ('integer', 'real') "
        "GROUP BY key, mi",
        (t0, t0, now),
    ):
        if isinstance(k, str) and k.startswith("c:") and 0 <= int(mi) < mins:
            rows.setdefault(k, {})[int(mi)] = float(v)
    mhz_map = {}
    ck_map = {}
    labels = {}
    evts = []
    prev_fp = {}
    for ts, data in conn.execute("SELECT ts, data FROM cells WHERE ts >= ? ORDER BY ts", (t0,)):
        for cell in deck_server._parse_cells_payload(data):
            pci = cell.get("pci")
            e = cell.get("earfcn")
            if pci is None or e is None:
                continue
            mhz = deck_server.earfcn_mhz(e)
            if mhz is None:
                continue
            k = f"L:{pci}:{e}"
            pci_val = deck_server._parse_lte_pci(pci)
            ck = f"c:{pci_val}" if pci_val is not None else None
            if ck is not None:
                ck_map[k] = ck
            mhz_map[k] = mhz
            labels.setdefault(k, f"PCI {pci}")
            mi = int((ts - t0) // 60)
            if 0 <= mi < mins:
                sig = deck_server._parse_lte_dbm(cell.get("rsrp"))
                if sig is None:
                    sig = deck_server._parse_lte_dbm(cell.get("rssi"))
                if sig is None and ck is not None:
                    hist_d = rows.get(ck)
                    if hist_d is not None and mi in hist_d:
                        sig = deck_server._parse_lte_dbm(hist_d[mi])
                d = rows.setdefault(k, {})
                if sig is not None:
                    cur = d.get(mi)
                    if cur is None or sig > cur:
                        d[mi] = sig
                else:
                    d.setdefault(mi, None)
            fp = deck_server.mib_fp(cell.get("mib"))
            if fp:
                if k in prev_fp and prev_fp[k] != fp:
                    evts.append({
                        "t": ts,
                        "mhz": mhz,
                        "rule": "CELL_RECONFIG",
                        "layer": "lte",
                        "k": k,
                        "detail": f"PCI {pci} EARFCN {e} MIB change",
                    })
                prev_fp[k] = fp
    keys_out = {}
    for k, d in rows.items():
        if not k.startswith("L:") or len(d) < 3 or k not in mhz_map:
            continue
        row = "".join(
            " " if m not in d else (chr(33) if d[m] is None else chr(max(33, min(126, int(d[m]) + 143))))
            for m in range(mins)
        )
        keys_out[k] = {"k": k, "mhz": mhz_map[k], "label": labels[k], "kind": "lte", "row": row}
        if k in ck_map:
            keys_out[k]["ck"] = ck_map[k]
    return keys_out, evts


class TestCellsCursorCache(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="cells_cursor_cache_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self._orig_rfdb = deck_server.RFDB
        deck_server.RFDB = self.db_path
        deck_server.invalidate_field_cache()

    def tearDown(self):
        deck_server.RFDB = self._orig_rfdb
        deck_server.invalidate_field_cache()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_parity_single_node_and_mib_reconfig(self):
        now = 1770000000.0  # exact multiple of 60 for deterministic bucket alignment
        conn = _init_db(self.db_path, with_node_id=False)
        try:
            # Older than 24h row (must be excluded)
            conn.execute(
                "INSERT INTO cells(ts, sim, data) VALUES (?, ?, ?)",
                (now - 90000, "OLD_SIM", json.dumps([{"pci": 99, "earfcn": 900, "rsrp": -80}])),
            )
            # Cell (101, 5180): 4 minutes with signal + MIB change across minutes and within a minute
            mib_a = {"dl_bw": 50, "phich": "normal", "sched_br": 1, "part_earfcn": 5180}
            mib_b = {"dl_bw": 100, "phich": "normal", "sched_br": 1, "part_earfcn": 5180}
            mib_c = {"dl_bw": 75, "phich": "ext", "sched_br": 1, "part_earfcn": 5180}
            sample_rows = [
                (now - 7200, "READY", [{"pci": 101, "earfcn": 5180, "rsrp": -92, "mib": mib_a}]),
                (now - 7140, "READY", [{"pci": 101, "earfcn": 5180, "rsrp": -88, "mib": mib_a}]),
                (now - 3600, "READY", [{"pci": 101, "earfcn": 5180, "rsrp": -85, "mib": mib_b}]),
                (now - 3570, "READY", [{"pci": 101, "earfcn": 5180, "rsrp": -81, "mib": mib_c}]),
                # Cell (202, 1950): no rsrp/rssi -> falls back to rssi_hist c:202
                (now - 1800, "ABSENT", [{"pci": 202, "earfcn": 1950}]),
                (now - 1740, "ABSENT", [{"pci": 202, "earfcn": 1950}]),
                (now - 1680, "ABSENT", [{"pci": 202, "earfcn": 1950}]),
                # Cell with missing earfcn (included in lte_truth & hist_bundle, skipped in field_bundle)
                (now - 900, "READY", [{"pci": 303}]),
                # Metadata-only row updating latest sim
                (now - 120, "NOT_READY", {"sim": "NOT_READY", "status": "idle"}),
            ]
            for ts, sim_val, payload in sample_rows:
                conn.execute(
                    "INSERT INTO cells(ts, sim, data) VALUES (?, ?, ?)",
                    (ts, sim_val, json.dumps(payload)),
                )
            conn.execute("INSERT INTO rssi_hist(key, ts, v) VALUES (?, ?, ?)", ("c:202", now - 1740, -76.0))
            conn.execute("INSERT INTO mib(ts, json) VALUES (?, ?)", (now - 60, json.dumps({"dl_bw": 100})))
            conn.commit()

            ref_truth = _ref_lte_truth(conn, now, hours=24)
            ref_hist = _ref_hist_cellcounts(conn, now)
            ref_keys, ref_evts = _ref_field_lte(conn, now)

            with mock.patch("time.time", return_value=now):
                got_truth = deck_server.lte_truth(24)
                got_hist = deck_server.hist_bundle()
                got_field = deck_server.field_bundle()

            self.assertEqual(got_truth, ref_truth)
            self.assertEqual(got_hist["cellcounts"], ref_hist)
            got_lte_keys = {k["k"]: k for k in got_field["keys"] if k["kind"] == "lte"}
            self.assertEqual(got_lte_keys, ref_keys)
            # Note: field_bundle deduplicates CELL_RECONFIG within 180s for same (rule, round(mhz), k)
            self.assertEqual(len(got_field["evts"]), 1)
            self.assertEqual(got_field["evts"][0]["rule"], "CELL_RECONFIG")
            self.assertEqual(got_field["evts"][0]["t"], ref_evts[0]["t"])
            self.assertEqual(got_field["evts"][0]["k"], "L:101:5180")
        finally:
            conn.close()

    def test_parity_multi_node_and_node_filtering(self):
        now = 1770000000.0
        conn = _init_db(self.db_path, with_node_id=True)
        try:
            conn.executemany(
                "INSERT INTO cells(ts, sim, data, node_id) VALUES (?, ?, ?, ?)",
                [
                    (now - 7200, "READY", json.dumps([{"pci": 10, "earfcn": 900}]), "node-a"),
                    (now - 7140, "READY", json.dumps([{"pci": 11, "earfcn": 900}]), "node-a"),
                    (now - 7080, "READY", json.dumps([{"pci": 10, "earfcn": 900}, {"pci": 20, "earfcn": 5180}]), "node-b"),
                    (now - 3600, "READY", json.dumps([{"pci": 30, "earfcn": 1950}]), "node-b"),
                ],
            )
            conn.commit()

            with mock.patch("time.time", return_value=now):
                for nid in (None, "node-a", "node-b", "node-missing"):
                    got = deck_server.hist_bundle(node_id=nid)
                    ref = _ref_hist_cellcounts(conn, now, node_id=nid)
                    self.assertEqual(got["cellcounts"], ref, f"Mismatch for node_id={nid}")
                got_truth = deck_server.lte_truth(24)
                ref_truth = _ref_lte_truth(conn, now, hours=24)
                self.assertEqual(got_truth, ref_truth)
        finally:
            conn.close()

    def test_incremental_cursor_decodes_only_new_rows_and_out_of_order_inserts(self):
        now = 1770000000.0
        conn = _init_db(self.db_path, with_node_id=True)
        try:
            for i in range(10):
                conn.execute(
                    "INSERT INTO cells(ts, sim, data, node_id) VALUES (?, ?, ?, ?)",
                    (now - 3600 + i * 60, "READY", json.dumps([{"pci": 101, "earfcn": 5180, "rsrp": -90}]), "node-a"),
                )
            conn.commit()

            orig_parse = deck_server._parse_cells_payload
            call_count = 0

            def counting_parse(data):
                nonlocal call_count
                call_count += 1
                return orig_parse(data)

            with mock.patch.object(deck_server, "_parse_cells_payload", side_effect=counting_parse):
                with mock.patch("time.time", return_value=now):
                    # Cold start decodes 10 rows once, shared across all three endpoints
                    deck_server.lte_truth(24)
                    self.assertEqual(call_count, 10)
                    deck_server.hist_bundle()
                    deck_server.field_bundle()
                    self.assertEqual(call_count, 10)

                    # Append 2 new rows: one recent and one out-of-order historical row inside 24h
                    conn.execute(
                        "INSERT INTO cells(ts, sim, data, node_id) VALUES (?, ?, ?, ?)",
                        (now - 60, "READY", json.dumps([{"pci": 102, "earfcn": 1950, "rsrp": -85}]), "node-a"),
                    )
                    conn.execute(
                        "INSERT INTO cells(ts, sim, data, node_id) VALUES (?, ?, ?, ?)",
                        (now - 7200, "READY", json.dumps([{"pci": 103, "earfcn": 600, "rsrp": -82}]), "node-b"),
                    )
                    conn.commit()

                    # Next refresh across all 3 endpoints must decode ONLY the 2 new rows
                    truth = deck_server.lte_truth(24)
                    hist_b = deck_server.hist_bundle(node_id="node-b")
                    deck_server.field_bundle()
                    self.assertEqual(call_count, 12)
                    self.assertEqual(truth, _ref_lte_truth(conn, now, hours=24))
                    self.assertEqual(hist_b["cellcounts"], _ref_hist_cellcounts(conn, now, node_id="node-b"))
        finally:
            conn.close()

    def test_empty_table_and_missing_table(self):
        now = 1770000000.0
        conn = _init_db(self.db_path, with_node_id=False)
        conn.close()
        with mock.patch("time.time", return_value=now):
            truth = deck_server.lte_truth(24)
            hist = deck_server.hist_bundle()
            field = deck_server.field_bundle()
        self.assertEqual(truth["cells"], [])
        self.assertEqual(truth["total_cells"], 0)
        self.assertEqual(hist["cellcounts"], [])
        self.assertEqual(field["keys"], [])

        # Missing cells table
        empty_db = os.path.join(self.tmpdir, "no_tables.db")
        sqlite3.connect(empty_db).close()
        deck_server.RFDB = empty_db
        with mock.patch("time.time", return_value=now):
            truth2 = deck_server.lte_truth(24)
            hist2 = deck_server.hist_bundle()
            field2 = deck_server.field_bundle()
        self.assertNotIn("cells", truth2)
        self.assertEqual(hist2["cellcounts"], [])
        self.assertEqual(field2["keys"], [])

    def test_db_replacement_and_rowid_reset_rebuild_cache(self):
        now = 1770000000.0
        conn = _init_db(self.db_path, with_node_id=False)
        for i in range(4):
            conn.execute(
                "INSERT INTO cells(ts, sim, data) VALUES (?, ?, ?)",
                (now - 600 + i * 60, "SIM_A", json.dumps([{"pci": 10, "earfcn": 900}])),
            )
        conn.commit()
        conn.close()

        with mock.patch("time.time", return_value=now):
            t1 = deck_server.lte_truth(24)
        self.assertEqual(t1["sim"], "SIM_A")
        self.assertEqual(t1["cells"][0]["pci"], 10)

        # Replace DB file atomically (new inode)
        new_path = os.path.join(self.tmpdir, "rf_new.db")
        conn2 = _init_db(new_path, with_node_id=False)
        conn2.execute(
            "INSERT INTO cells(ts, sim, data) VALUES (?, ?, ?)",
            (now - 300, "SIM_B", json.dumps([{"pci": 20, "earfcn": 5180}])),
        )
        conn2.commit()
        conn2.close()
        os.replace(new_path, self.db_path)

        with mock.patch("time.time", return_value=now):
            t2 = deck_server.lte_truth(24)
        self.assertEqual(t2["sim"], "SIM_B")
        self.assertEqual([c["pci"] for c in t2["cells"]], [20])

        # Same inode, DELETE + INSERT reusing rowid=1
        conn3 = sqlite3.connect(self.db_path)
        conn3.execute("DELETE FROM cells")
        conn3.execute(
            "INSERT INTO cells(ts, sim, data) VALUES (?, ?, ?)",
            (now - 120, "SIM_C", json.dumps([{"pci": 30, "earfcn": 1950}])),
        )
        conn3.commit()
        conn3.close()

        with mock.patch("time.time", return_value=now):
            t3 = deck_server.lte_truth(24)
        self.assertEqual(t3["sim"], "SIM_C")
        self.assertEqual([c["pci"] for c in t3["cells"]], [30])

    def test_invalidate_field_cache_clears_cells_cache_and_fleet_ingest_is_incremental(self):
        now = time.time()
        conn = _init_db(self.db_path, with_node_id=True)
        for i in range(5):
            conn.execute(
                "INSERT INTO cells(ts, sim, data, node_id) VALUES (?, ?, ?, ?)",
                (now - 600 + i * 60, "READY", json.dumps([{"pci": 101, "earfcn": 5180}]), "deck-local"),
            )
        conn.commit()
        conn.close()

        deck_server.lte_truth(24)
        self.assertTrue(deck_server._CELLS_CACHE["initialized"])
        self.assertEqual(deck_server._CELLS_CACHE["last_rowid"], 5)

        # Explicit invalidate_field_cache() must clear shared cells cursor cache
        deck_server.invalidate_field_cache()
        self.assertFalse(deck_server._CELLS_CACHE["initialized"])
        self.assertEqual(deck_server._CELLS_CACHE["last_rowid"], 0)
        self.assertEqual(deck_server._CELLS_CACHE["minutes"], {})

        # Warm cache again, then ingest via fleet_ingest() -> must only decode newly ingested rows
        deck_server.lte_truth(24)
        orig_parse = deck_server._parse_cells_payload
        call_count = 0

        def counting_parse(data):
            nonlocal call_count
            call_count += 1
            return orig_parse(data)

        ingest_res = deck_server.fleet_ingest(
            {
                "node_id": "scout-01",
                "role": "scout",
                "ts": now,
                "tables": {
                    "cells": [
                        {"ts": now - 30, "sim": "READY", "data": json.dumps([{"pci": 202, "earfcn": 1950}])},
                    ]
                },
            }
        )
        self.assertTrue(ingest_res["ok"])
        with mock.patch.object(deck_server, "_parse_cells_payload", side_effect=counting_parse):
            hist_scout = deck_server.hist_bundle(node_id="scout-01")
        self.assertEqual(call_count, 1)
        self.assertEqual(sum(cnt for _, cnt in hist_scout["cellcounts"]), 1)

    def test_custom_hours_lte_truth_under_and_over_24h(self):
        now = 1770000000.0
        conn = _init_db(self.db_path, with_node_id=False)
        try:
            conn.executemany(
                "INSERT INTO cells(ts, sim, data) VALUES (?, ?, ?)",
                [
                    (now - 36 * 3600, "SIM_OLD", json.dumps([{"pci": 1, "earfcn": 900}])),
                    (now - 10 * 3600, "SIM_MID", json.dumps([{"pci": 2, "earfcn": 900}])),
                    (now - 1 * 3600, "SIM_NEW", json.dumps([{"pci": 3, "earfcn": 900}])),
                ],
            )
            conn.commit()
            with mock.patch("time.time", return_value=now):
                self.assertEqual(deck_server.lte_truth(hours=6), _ref_lte_truth(conn, now, hours=6))
                self.assertEqual(deck_server.lte_truth(hours=24), _ref_lte_truth(conn, now, hours=24))
                self.assertEqual(deck_server.lte_truth(hours=48), _ref_lte_truth(conn, now, hours=48))
        finally:
            conn.close()

    def test_lte_truth_peak_heap_bounded_and_no_fetchall(self):
        now = 1770000000.0
        conn = _init_db(self.db_path, with_node_id=False)
        try:
            payload = json.dumps([
                {"pci": 101, "earfcn": 5180, "rsrp": -85},
                {"pci": 102, "earfcn": 1950, "rsrp": -92},
            ])
            rows = [(now - 86300 + i * 8.6, "READY", payload) for i in range(10000)]
            conn.executemany("INSERT INTO cells(ts, sim, data) VALUES (?, ?, ?)", rows)
            conn.commit()
        finally:
            conn.close()

        with mock.patch("time.time", return_value=now):
            # Cold start
            tracemalloc.start()
            res1 = deck_server.lte_truth(24)
            _, peak_cold = tracemalloc.get_traced_memory()
            tracemalloc.stop()

            # Warm steady-state
            tracemalloc.start()
            res2 = deck_server.lte_truth(24)
            _, peak_warm = tracemalloc.get_traced_memory()
            tracemalloc.stop()

        self.assertEqual(res1["total_cells"], 2)
        self.assertEqual(res2["total_cells"], 2)
        self.assertLess(peak_cold, 5 * 1024 * 1024, f"Cold peak heap too high: {peak_cold}")
        self.assertLess(peak_warm, 1 * 1024 * 1024, f"Warm peak heap too high: {peak_warm}")


if __name__ == "__main__":
    unittest.main()
