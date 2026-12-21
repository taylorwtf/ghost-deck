#!/usr/bin/env python3
"""Unit and HTTP streaming tests for GNSS-to-RF correlation and schema-safe GeoJSON export."""

import json
import math
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import geo_correlate  # noqa: E402


class _NoFetchallCursor:
    def __init__(self, inner, calls):
        self._inner = inner
        self._calls = calls

    @property
    def description(self):
        return self._inner.description

    def __iter__(self):
        return iter(self._inner)

    def fetchmany(self, size=1):
        self._calls.append(size)
        return self._inner.fetchmany(size)

    def fetchall(self):
        raise AssertionError("streaming GeoJSON export must not call fetchall()")


class _NoFetchallConn:
    def __init__(self, inner, calls):
        self._inner = inner
        self._calls = calls

    def execute(self, sql, *args, **kwargs):
        cur = self._inner.execute(sql, *args, **kwargs)
        if sql.strip().lower().startswith(("select", "pragma")):
            return _NoFetchallCursor(cur, self._calls)
        return cur

    def close(self):
        return self._inner.close()


def _create_full_rf_db(db_path, extra_node_id=False, include_sib1=True):
    conn = sqlite3.connect(db_path)
    nid_col = ", node_id TEXT" if extra_node_id else ""
    conn.execute(
        f"CREATE TABLE gnss(ts REAL, lat REAL, lon REAL, alt REAL, sats INTEGER, cn0 REAL{nid_col})"
    )
    conn.execute(
        f"CREATE TABLE wifi(bssid TEXT PRIMARY KEY, ssid TEXT, chan INTEGER, mhz INTEGER, "
        f"rssi INTEGER, cipher TEXT, vendor TEXT, first REAL, last REAL{nid_col})"
    )
    conn.execute(f"CREATE TABLE cells(ts REAL, sim TEXT, data TEXT{nid_col})")
    conn.execute(f"CREATE TABLE events(ts REAL, src TEXT, kind TEXT, data TEXT{nid_col})")
    conn.execute("CREATE TABLE rssi_hist(key TEXT, ts REAL, v REAL)")
    conn.execute("CREATE TABLE watch(key TEXT PRIMARY KEY, ts REAL)")
    if include_sib1:
        conn.execute(f"CREATE TABLE sib1(ts REAL, pci INTEGER, earfcn INTEGER, data TEXT{nid_col})")
    conn.commit()
    return conn


class TestGeoCorrelateParamsAndValidation(unittest.TestCase):
    def test_validate_gnss_coords_rejects_invalid_values(self):
        self.assertEqual(geo_correlate.validate_gnss_coords(37.7, -122.4), (37.7, -122.4))
        self.assertEqual(geo_correlate.validate_gnss_coords(-90, 180), (-90.0, 180.0))
        self.assertEqual(geo_correlate.validate_gnss_coords(90, -180), (90.0, -180.0))
        bad_pairs = [
            (None, -122.4),
            (37.7, None),
            (float("nan"), -122.4),
            (37.7, float("nan")),
            (float("inf"), -122.4),
            (37.7, float("-inf")),
            (90.001, 0.0),
            (-90.001, 0.0),
            (0.0, 180.001),
            (0.0, -180.001),
            ("not-a-num", 0.0),
            (True, 0.0),
            (0.0, False),
        ]
        for lat, lon in bad_pairs:
            self.assertIsNone(geo_correlate.validate_gnss_coords(lat, lon), f"Expected reject for {(lat, lon)}")

    def test_parse_export_params_defaults_clamping_and_errors(self):
        defaults = geo_correlate.parse_export_params({})
        self.assertEqual(defaults["layers"], ("gnss",))
        self.assertEqual(defaults["max_fix_age_s"], 30.0)
        self.assertEqual(defaults["clock_skew_s"], 0.0)
        self.assertIsNone(defaults["since"])
        self.assertIsNone(defaults["until"])
        self.assertIsNone(defaults["node_id"])

        clamped = geo_correlate.parse_export_params({
            "layers": ["gnss,wifi,cells,sib1,events"],
            "max_fix_age_s": ["99999"],
            "clock_skew_s": ["-999"],
        })
        self.assertEqual(clamped["layers"], ("gnss", "wifi", "cells", "sib1", "events"))
        self.assertEqual(clamped["max_fix_age_s"], 3600.0)
        self.assertEqual(clamped["clock_skew_s"], -300.0)

        clamped_low = geo_correlate.parse_export_params({
            "max_fix_age_s": ["-5"],
            "clock_skew_s": ["500"],
            "node_offsets": ["scout1:400,scout2:-400"],
        })
        self.assertEqual(clamped_low["max_fix_age_s"], 0.0)
        self.assertEqual(clamped_low["clock_skew_s"], 300.0)
        self.assertEqual(clamped_low["node_offsets"], {"scout1": 300.0, "scout2": -300.0})

        bad_queries = [
            {"layers": [""]},
            {"layers": ["gnss,unknown"]},
            {"max_fix_age_s": ["abc"]},
            {"max_fix_age_s": ["nan"]},
            {"max_fix_age_s": ["inf"]},
            {"clock_skew_s": ["-inf"]},
            {"since": ["not-a-ts"]},
            {"until": ["nan"]},
            {"since": ["2000"], "until": ["1000"]},
            {"node_id": ["   "]},
            {"node_offsets": ["missing-colon"]},
            {"node_offsets": ["scout1:nan"]},
        ]
        for q in bad_queries:
            with self.assertRaises(ValueError, msg=f"Expected ValueError for {q}"):
                geo_correlate.parse_export_params(q)


class TestGeoCorrelateAndHttpExport(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_geo_corr_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.export_dir = os.path.join(self.tmpdir, "export")
        self.token = "test-geo-token-0123456789abcdef"

        self._orig_rfdb = deck_server.RFDB
        self._orig_export_dir = deck_server.EXPORT_DIR
        self._orig_token = deck_server.AUTH_TOKEN

        deck_server.RFDB = self.db_path
        deck_server.EXPORT_DIR = self.export_dir
        deck_server.AUTH_TOKEN = self.token

    def tearDown(self):
        deck_server.RFDB = self._orig_rfdb
        deck_server.EXPORT_DIR = self._orig_export_dir
        deck_server.AUTH_TOKEN = self._orig_token
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _start_server(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        return httpd, port

    def _http_get(self, port, path, auth=True):
        headers = {"Authorization": "Bearer " + self.token} if auth else {}
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.headers.get("Content-Type"), resp.read().decode("utf-8")
        except urllib.error.HTTPError as err:
            return err.code, err.headers.get("Content-Type"), err.read().decode("utf-8")

    def test_extra_node_id_column_ordering_and_invalid_coord_filtering(self):
        conn = _create_full_rf_db(self.db_path, extra_node_id=True)
        # Insert out-of-order timestamps + invalid rows
        conn.executemany(
            "INSERT INTO gnss VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (1700000030.0, 37.73, -122.43, 30.0, 9, 34.0, "deck-1"),
                (1700000010.0, 37.71, -122.41, 10.0, 8, 32.0, "deck-1"),
                (1700000020.0, None, -122.42, 20.0, 7, 30.0, "deck-1"),
                (1700000021.0, float("nan"), -122.42, 20.0, 7, 30.0, "deck-1"),
                (1700000022.0, 95.0, -122.42, 20.0, 7, 30.0, "deck-1"),
                (1700000023.0, 37.72, 185.0, 20.0, 7, 30.0, "deck-1"),
                (1700000024.0, float("inf"), -122.42, 20.0, 7, 30.0, "deck-1"),
                (1700000025.0, "bad-lat", -122.42, 20.0, 7, 30.0, "deck-1"),
                (1700000020.0, 37.72, -122.42, 20.0, 10, 36.0, "scout-1"),
            ],
        )
        conn.commit()
        conn.close()

        httpd, port = self._start_server()
        try:
            status, ctype, body = self._http_get(port, "/api/export/geojson")
            self.assertEqual(status, 200)
            self.assertEqual(ctype, "application/geo+json")
            data = json.loads(body)
            self.assertEqual(data["type"], "FeatureCollection")
            feats = data["features"]
            self.assertEqual(len(feats), 3)
            # Strictly ordered by ts ASC
            self.assertEqual([f["properties"]["ts"] for f in feats], [1700000010.0, 1700000020.0, 1700000030.0])
            self.assertEqual(feats[0]["geometry"]["coordinates"], [-122.41, 37.71])
            self.assertEqual(feats[1]["properties"]["node_id"], "scout-1")
            self.assertEqual(feats[1]["properties"]["feature_kind"], "gnss")
            self.assertEqual(data["meta"]["invalid_gnss"], 6)
            self.assertEqual(data["meta"]["layers"], ["gnss"])
            self.assertIn("note", data["meta"])
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_multi_layer_correlation_unmatched_and_streaming_without_fetchall(self):
        conn = _create_full_rf_db(self.db_path, extra_node_id=True, include_sib1=True)
        conn.executemany(
            "INSERT INTO gnss VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (1000.0, 37.700, -122.400, 10.0, 8, 33.0, "scout-a"),
                (1050.0, 37.750, -122.450, 15.0, 9, 35.0, "scout-a"),
                (1200.0, 37.800, -122.500, 20.0, 10, 36.0, "scout-b"),
            ],
        )
        conn.executemany(
            "INSERT INTO wifi VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("aa:bb:cc:dd:ee:01", "NearAP", 6, 2437, -55, "WPA2", "Acme", 990.0, 1005.0, "deck-1"),
                ("aa:bb:cc:dd:ee:02", "FarAP", 11, 2462, -70, "WPA2", "Acme", 1100.0, 1110.0, "deck-1"),
            ],
        )
        conn.executemany(
            "INSERT INTO cells VALUES (?, ?, ?, ?)",
            [
                (1048.0, "READY", json.dumps([{"pci": 42, "earfcn": 5110}, {"pci": 43, "earfcn": 900}]), "deck-1"),
                (1500.0, "READY", json.dumps([{"pci": 99, "earfcn": 5110}]), "deck-1"),
            ],
        )
        conn.executemany(
            "INSERT INTO sib1 VALUES (?, ?, ?, ?, ?)",
            [
                (1197.5, 42, 5110, json.dumps({"plmn": "310-410", "tac": 1234}), "deck-1"),
                (1600.0, 42, 5110, json.dumps({"plmn": "310-410"}), "deck-1"),
            ],
        )
        conn.executemany(
            "INSERT INTO events VALUES (?, ?, ?, ?, ?)",
            [
                (1002.0, "RF", "NEW_BSSID", "aa:bb:cc:dd:ee:01", "deck-1"),
                (1700.0, "RF", "NEW_CELL", "earfcn=5110", "deck-1"),
            ],
        )
        conn.commit()
        conn.close()

        orig_s2_db = deck_server.s2_db
        fetchmany_calls = []
        with mock.patch.object(deck_server, "EXPORT_BATCH_ROWS", 2), \
             mock.patch.object(
                 deck_server,
                 "s2_db",
                 side_effect=lambda: _NoFetchallConn(orig_s2_db(), fetchmany_calls),
             ):
            chunks = list(
                deck_server.iter_geojson_export(
                    layers=("gnss", "wifi", "cells", "sib1", "events"),
                    max_fix_age_s=30.0,
                )
            )

        self.assertGreater(len(chunks), 4)
        self.assertTrue(fetchmany_calls)
        self.assertTrue(all(sz == 2 for sz in fetchmany_calls))

        parsed = json.loads("".join(chunks))
        self.assertEqual(parsed["type"], "FeatureCollection")
        by_kind = {}
        for feat in parsed["features"]:
            by_kind.setdefault(feat["properties"]["feature_kind"], []).append(feat)

        self.assertEqual(len(by_kind["gnss"]), 3)
        self.assertEqual(len(by_kind["wifi"]), 1)
        self.assertEqual(by_kind["wifi"][0]["geometry"]["coordinates"], [-122.400, 37.700])
        self.assertEqual(by_kind["wifi"][0]["properties"]["fix_age_ms"], 5000)
        self.assertEqual(by_kind["wifi"][0]["properties"]["gnss_ts"], 1000.0)
        self.assertEqual(by_kind["wifi"][0]["properties"]["node_id"], "deck-1")
        self.assertEqual(by_kind["wifi"][0]["properties"]["gnss_node_id"], "scout-a")
        self.assertEqual(by_kind["wifi"][0]["properties"]["bssid"], "aa:bb:cc:dd:ee:01")

        self.assertEqual(len(by_kind["cells"]), 2)
        self.assertEqual(by_kind["cells"][0]["geometry"]["coordinates"], [-122.450, 37.750])
        self.assertEqual(by_kind["cells"][0]["properties"]["fix_age_ms"], 2000)
        self.assertEqual(by_kind["cells"][0]["properties"]["pci"], 42)
        self.assertAlmostEqual(by_kind["cells"][0]["properties"]["mhz"], 739.0, places=1)

        self.assertEqual(len(by_kind["sib1"]), 1)
        self.assertEqual(by_kind["sib1"][0]["geometry"]["coordinates"], [-122.500, 37.800])
        self.assertEqual(by_kind["sib1"][0]["properties"]["fix_age_ms"], 2500)
        self.assertEqual(by_kind["sib1"][0]["properties"]["data"]["plmn"], "310-410")
        self.assertEqual(by_kind["sib1"][0]["properties"]["gnss_node_id"], "scout-b")

        self.assertEqual(len(by_kind["events"]), 1)
        self.assertEqual(by_kind["events"][0]["geometry"]["coordinates"], [-122.400, 37.700])
        self.assertEqual(by_kind["events"][0]["properties"]["fix_age_ms"], 2000)
        self.assertEqual(by_kind["events"][0]["properties"]["kind"], "NEW_BSSID")

        # 1 unmatched wifi + 1 unmatched cells + 1 unmatched sib1 + 1 unmatched events = 4
        self.assertEqual(parsed["meta"]["unmatched"], 4)
        self.assertEqual(
            parsed["meta"]["unmatched_by_layer"],
            {"wifi": 1, "cells": 1, "sib1": 1, "events": 1},
        )
        self.assertEqual(parsed["meta"]["skipped_layers"], [])

    def test_clock_skew_and_per_node_offsets_align_drifted_scout_tracks(self):
        conn = _create_full_rf_db(self.db_path, extra_node_id=True, include_sib1=False)
        # Scout-1 clock is +45s ahead of deck RF clock; Scout-2 clock is -40s behind deck RF clock.
        conn.executemany(
            "INSERT INTO gnss VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (1045.0, 37.710, -122.410, 12.0, 9, 34.0, "scout-1"),
                (1960.0, 37.810, -122.510, 18.0, 10, 36.0, "scout-2"),
            ],
        )
        conn.executemany(
            "INSERT INTO events VALUES (?, ?, ?, ?, ?)",
            [
                (1000.0, "RF", "NEW_BSSID", "ap-1", "deck-1"),
                (2000.0, "RF", "NEW_BSSID", "ap-2", "deck-1"),
            ],
        )
        conn.commit()
        conn.close()

        httpd, port = self._start_server()
        try:
            # Without skew, both events are > 10s away -> unmatched
            st0, _, b0 = self._http_get(port, "/api/export/geojson?layers=events&max_fix_age_s=10")
            self.assertEqual(st0, 200)
            d0 = json.loads(b0)
            self.assertEqual(len(d0["features"]), 0)
            self.assertEqual(d0["meta"]["unmatched"], 2)

            # With global clock_skew_s=45, event at 1000 aligns with scout-1 fix at 1045 (0ms age)
            st1, _, b1 = self._http_get(
                port, "/api/export/geojson?layers=events&max_fix_age_s=10&clock_skew_s=45"
            )
            self.assertEqual(st1, 200)
            d1 = json.loads(b1)
            self.assertEqual(len(d1["features"]), 1)
            self.assertEqual(d1["features"][0]["geometry"]["coordinates"], [-122.410, 37.710])
            self.assertEqual(d1["features"][0]["properties"]["fix_age_ms"], 0)
            self.assertEqual(d1["meta"]["clock_skew_s"], 45.0)
            self.assertEqual(d1["meta"]["unmatched"], 1)

            # With per-node offsets, both scout-1 (+45) and scout-2 (-40) align simultaneously
            qs = urllib.parse.urlencode({
                "layers": "events,sib1",
                "max_fix_age_s": "5",
                "node_offsets": "scout-1:45,scout-2:-40",
            })
            st2, _, b2 = self._http_get(port, f"/api/export/geojson?{qs}")
            self.assertEqual(st2, 200)
            d2 = json.loads(b2)
            self.assertEqual(len(d2["features"]), 2)
            self.assertEqual(d2["features"][0]["properties"]["gnss_node_id"], "scout-1")
            self.assertEqual(d2["features"][0]["properties"]["fix_age_ms"], 0)
            self.assertEqual(d2["features"][1]["properties"]["gnss_node_id"], "scout-2")
            self.assertEqual(d2["features"][1]["properties"]["fix_age_ms"], 0)
            self.assertEqual(d2["meta"]["node_offsets"], {"scout-1": 45.0, "scout-2": -40.0})
            self.assertEqual(d2["meta"]["skipped_layers"], ["sib1"])
            self.assertEqual(d2["meta"]["unmatched"], 0)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_since_until_window_and_node_id_filter_and_http_400_and_401(self):
        conn = _create_full_rf_db(self.db_path, extra_node_id=True, include_sib1=False)
        conn.executemany(
            "INSERT INTO gnss VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (995.0, 37.700, -122.400, 10.0, 8, 32.0, "node-a"),
                (1050.0, 37.750, -122.450, 10.0, 8, 32.0, "node-b"),
            ],
        )
        conn.executemany(
            "INSERT INTO events VALUES (?, ?, ?, ?, ?)",
            [
                (1000.0, "RF", "INFO", "at-boundary", "node-a"),
                (1051.0, "RF", "INFO", "other-node", "node-b"),
            ],
        )
        conn.commit()
        conn.close()

        httpd, port = self._start_server()
        try:
            # Auth preserved with query params
            st_unauth, _, _ = self._http_get(port, "/api/export/geojson?layers=gnss,events", auth=False)
            self.assertEqual(st_unauth, 401)

            # Malformed query params return HTTP 400 JSON
            for bad in (
                "/api/export/geojson?layers=bogus",
                "/api/export/geojson?max_fix_age_s=notanumber",
                "/api/export/geojson?clock_skew_s=nan",
                "/api/export/geojson?since=2000&until=1000",
            ):
                st_bad, _, body_bad = self._http_get(port, bad)
                self.assertEqual(st_bad, 400, f"Expected 400 for {bad}")
                self.assertIn("error", json.loads(body_bad))

            # since=1000 still matches GNSS fix at 995 via window padding; node_id=node-a filters out node-b
            st_ok, _, body_ok = self._http_get(
                port, "/api/export/geojson?layers=events&since=1000&until=1100&node_id=node-a&max_fix_age_s=10"
            )
            self.assertEqual(st_ok, 200)
            parsed = json.loads(body_ok)
            self.assertEqual(len(parsed["features"]), 1)
            self.assertEqual(parsed["features"][0]["properties"]["data"], "at-boundary")
            self.assertEqual(parsed["features"][0]["properties"]["fix_age_ms"], 5000)
            self.assertEqual(parsed["meta"]["node_id"], "node-a")
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_wifi_falls_back_to_rssi_hist_when_last_missing(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE gnss(ts REAL, lat REAL, lon REAL)")
        conn.execute("CREATE TABLE wifi(bssid TEXT, ssid TEXT)")
        conn.execute("CREATE TABLE rssi_hist(key TEXT, ts REAL, v REAL)")
        conn.execute("INSERT INTO gnss VALUES (2000.0, 37.77, -122.42)")
        conn.execute("INSERT INTO wifi VALUES ('aa:bb:cc:dd:ee:11', 'HistAP')")
        conn.execute("INSERT INTO rssi_hist VALUES ('w:AA:BB:CC:DD:EE:11', 2003.0, -58)")
        conn.commit()
        conn.close()

        parsed = json.loads(deck_server.geojson_export(layers=("wifi",), max_fix_age_s=10.0))
        self.assertEqual(len(parsed["features"]), 1)
        feat = parsed["features"][0]
        self.assertEqual(feat["geometry"]["coordinates"], [-122.42, 37.77])
        self.assertEqual(feat["properties"]["bssid"], "aa:bb:cc:dd:ee:11")
        self.assertEqual(feat["properties"]["fix_age_ms"], 3000)

    def test_field_bundle_and_bulk_snapshot_spatial_enrichment(self):
        conn = _create_full_rf_db(self.db_path, extra_node_id=False, include_sib1=True)
        conn.execute("CREATE TABLE phy(ts REAL, rssi REAL)")
        conn.execute("CREATE TABLE mib(ts REAL, json TEXT)")
        conn.execute("CREATE TABLE paging(ts REAL, imsi TEXT)")
        now = time.time()
        t_obs = now - 120.0
        conn.execute("INSERT INTO gnss VALUES (?, ?, ?, ?, ?, ?)", (t_obs - 2.0, 37.7749, -122.4194, 15.0, 9, 34.0))
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            ("aa:bb:cc:dd:ee:77", "FieldAP", 6, 2437, -55, "WPA2", "Acme", t_obs - 300, t_obs),
        )
        for idx in range(4):
            conn.execute(
                "INSERT INTO rssi_hist VALUES (?, ?, ?)",
                ("w:aa:bb:cc:dd:ee:77", t_obs - (3 - idx) * 60.0, -55.0),
            )
        conn.execute(
            "INSERT INTO events VALUES (?, ?, ?, ?)",
            (t_obs, "RF", "NEW_BSSID", "aa:bb:cc:dd:ee:77"),
        )
        conn.execute(
            "INSERT INTO cells VALUES (?, ?, ?)",
            (t_obs, "READY", json.dumps([{"pci": 11, "earfcn": 5110}])),
        )
        conn.execute("INSERT INTO phy VALUES (?, ?)", (t_obs, -70.0))
        conn.execute("INSERT INTO mib VALUES (?, ?)", (t_obs, '{"sfn":1}'))
        conn.execute("INSERT INTO paging VALUES (?, ?)", (t_obs, "00101"))
        conn.commit()
        conn.close()

        # 1. field_bundle() spatial enrichment
        fb = deck_server.field_bundle()
        self.assertIn("gnss_latest", fb)
        self.assertAlmostEqual(fb["gnss_latest"]["lat"], 37.7749, places=4)
        self.assertEqual(len(fb["keys"]), 1)
        self.assertAlmostEqual(fb["keys"][0]["lat"], 37.7749, places=4)
        self.assertEqual(fb["keys"][0]["fix_age_ms"], 2000)
        self.assertEqual(len(fb["evts"]), 1)
        self.assertAlmostEqual(fb["evts"][0]["lon"], -122.4194, places=4)
        self.assertEqual(fb["evts"][0]["fix_age_ms"], 2000)

        # 2. Bulk snapshot export writes correlated.geojson without changing manifest table count
        res = deck_server.do_action({"action": "export"}, auth_token=self.token)
        self.assertTrue(res["ok"])
        self.assertEqual(res["tables"], 7)
        self.assertEqual(res.get("correlated_geojson"), "correlated.geojson")
        geo_path = os.path.join(res["dir"], "correlated.geojson")
        self.assertTrue(os.path.isfile(geo_path))
        with open(geo_path, "r", encoding="utf-8") as fh:
            snap_geo = json.load(fh)
        self.assertEqual(snap_geo["type"], "FeatureCollection")
        kinds = {f["properties"]["feature_kind"] for f in snap_geo["features"]}
        self.assertTrue({"gnss", "wifi", "cells", "events"}.issubset(kinds))

        # 3. /api/exportfile?dir=<bundle>&table=correlated serves correlated.geojson
        httpd, port = self._start_server()
        try:
            bundle_name = os.path.basename(res["dir"])
            st, ctype, body = self._http_get(port, f"/api/exportfile?dir={bundle_name}&table=correlated")
            self.assertEqual(st, 200)
            self.assertIn("application/geo+json", ctype)
            self.assertEqual(json.loads(body)["type"], "FeatureCollection")
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
