#!/usr/bin/env python3
"""Tests for authenticated POST /api/fleet/ingest survey batches and deck/scout_pusher.py."""

import http.client
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

from deck import deck_server, scout_pusher


SAMPLE_TELEPHONY_B66 = """
Phone Id=0
  mSimState=READY
  mCellInfo=[CellInfoLte:{mRegistered=YES mTimeStamp=12345ns mCellConnectionStatus=1
    CellIdentityLte:{ mCi=12345678 mPci=281 mTac=4321 mEarfcn=66786 mBands=[66] mMcc=310 mMnc=260 }
    CellSignalStrengthLte: rssi=-67 rsrp=-95 rsrq=-10 rssnr=12 cqi=10 ta=2147483647 level=3
  }, CellInfoLte:{mRegistered=NO mTimeStamp=12345ns mCellConnectionStatus=0
    CellIdentityLte:{ mCi=2147483647 mPci=104 mTac=2147483647 mEarfcn=66786 mBands=[66] mMcc=310 mMnc=260 }
    CellSignalStrengthLte: rssi=2147483647 rsrp=-108 rsrq=-14 rssnr=2147483647 cqi=2147483647 level=2
  }]
Local Logs:
  CellInfoLte:{mRegistered=YES CellIdentityLte:{ mPci=499 mEarfcn=66786 } CellSignalStrengthLte: rsrp=-70}
"""

SAMPLE_LOCATION_A15 = """
Location Providers:
  gps provider:
    last coarse location=Location[gps 37.000000,-122.000000 hAcc=2000.0 et=+1h0m0s]
    last location=Location[gps 37.774929,-122.419416 hAcc=4.2 et=+1h2m3s456ms alt=18.5 vel=1.2]
  network provider:
    last location=Location[network 37.770000,-122.410000 hAcc=35.0 et=+1h2m0s0ms]
"""


class _LiveDeckServerMixin:
    def _start_deck_server(self, tmpdir, auth_token="scout-test-token-123", fleet_tokens=None):
        self._orig_rfdb = deck_server.RFDB
        self._orig_auth = deck_server.AUTH_TOKEN
        self._orig_log = deck_server.FLEET_INGEST_LOG
        self._orig_log_max = deck_server.FLEET_INGEST_LOG_MAX_BYTES
        self._orig_env = {
            k: os.environ.get(k)
            for k in (
                "DECK_AUTH_TOKEN",
                "DECK_FLEET_INGEST_TOKEN",
                "DECK_FLEET_TOKENS",
                "DECK_BIND_HOST",
                "DECK_TOKEN_FILE",
            )
        }

        self.db_path = os.path.join(tmpdir, "rf.db")
        self.survey_log_path = os.path.join(tmpdir, "fleet_ingest.jsonl")
        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = auth_token
        deck_server.FLEET_INGEST_LOG = self.survey_log_path
        os.environ["DECK_AUTH_TOKEN"] = auth_token
        os.environ.pop("DECK_FLEET_INGEST_TOKEN", None)
        if fleet_tokens is not None:
            os.environ["DECK_FLEET_TOKENS"] = json.dumps(fleet_tokens)
        else:
            os.environ.pop("DECK_FLEET_TOKENS", None)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.server_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.server_thread.start()
        return self.port

    def _stop_deck_server(self):
        if getattr(self, "httpd", None) is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None
        if getattr(self, "server_thread", None) is not None:
            self.server_thread.join(timeout=5)
            self.server_thread = None
        deck_server.RFDB = self._orig_rfdb
        deck_server.AUTH_TOKEN = self._orig_auth
        deck_server.FLEET_INGEST_LOG = self._orig_log
        deck_server.FLEET_INGEST_LOG_MAX_BYTES = self._orig_log_max
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _http_request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = dict(headers or {})
        raw = None
        if body is not None:
            if isinstance(body, (bytes, bytearray)):
                raw = bytes(body)
            elif isinstance(body, str):
                raw = body.encode("utf-8")
            else:
                raw = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        try:
            conn.request(method, path, body=raw, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, dict(resp.getheaders()), data
        finally:
            conn.close()


class TestFleetSurveyIngestAPI(_LiveDeckServerMixin, unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmpdir = self._td.name
        self.token = "scout-bearer-secret-999"
        self._start_deck_server(
            self.tmpdir,
            auth_token=self.token,
            fleet_tokens={"scout-01": "node-bound-token-01"},
        )

    def tearDown(self):
        self._stop_deck_server()
        self._td.cleanup()

    def _valid_batch(self, ts=None, sample_id="s-001", node_id="scout-01"):
        t = time.time() - 5.0 if ts is None else ts
        return {
            "node_id": node_id,
            "role": "scout",
            "batch_id": "batch-001",
            "samples": [
                {
                    "sample_id": sample_id,
                    "ts": t,
                    "sim": "READY",
                    "cells": [
                        {
                            "pci": 281,
                            "earfcn": 66786,
                            "ci": 12345678,
                            "tac": 4321,
                            "mcc": "310",
                            "mnc": "260",
                            "rsrp": -95,
                            "rsrq": -10,
                            "rssi": -67,
                            "band": "B66",
                            "dl_mhz": 2145.0,
                            "registered": True,
                        }
                    ],
                    "gnss": {
                        "lat": 37.774929,
                        "lon": -122.419416,
                        "alt_m": 18.5,
                        "accuracy_m": 4.2,
                        "speed_mps": 1.2,
                        "provider": "gps",
                        "reported_time": "+1h2m3s456ms",
                    },
                }
            ],
        }

    def test_auth_enforcement_and_no_query_tokens(self):
        payload = self._valid_batch()

        # Missing Authorization header -> 401
        st, hdrs, _ = self._http_request("POST", "/api/fleet/ingest", body=payload)
        self.assertEqual(st, 401)
        self.assertIn("Bearer", hdrs.get("WWW-Authenticate", ""))

        # Invalid bearer token -> 401
        st, _, _ = self._http_request(
            "POST",
            "/api/fleet/ingest",
            body=payload,
            headers={"Authorization": "Bearer wrong-token"},
        )
        self.assertEqual(st, 401)

        # Query-string token must NEVER be accepted on POST /api/fleet/ingest
        st, _, _ = self._http_request(
            "POST",
            f"/api/fleet/ingest?token={self.token}",
            body=payload,
        )
        self.assertEqual(st, 401)

        # Per-node token cannot spoof another node_id -> 403
        spoofed = self._valid_batch(node_id="scout-02")
        st, _, _ = self._http_request(
            "POST",
            "/api/fleet/ingest",
            body=spoofed,
            headers={"Authorization": "Bearer node-bound-token-01"},
        )
        self.assertEqual(st, 403)

        # Valid per-node token for matching node_id -> 200
        st, _, raw = self._http_request(
            "POST",
            "/api/fleet/ingest",
            body=payload,
            headers={"Authorization": "Bearer node-bound-token-01"},
        )
        self.assertEqual(st, 200)
        body = json.loads(raw)
        self.assertTrue(body["ok"])
        self.assertEqual(body["accepted"], 1)

    def test_fail_closed_non_loopback_bind_without_token(self):
        orig_env_tok = os.environ.pop("DECK_AUTH_TOKEN", None)
        orig_tok_val = deck_server.AUTH_TOKEN
        deck_server.AUTH_TOKEN = None
        missing_token_file = os.path.join(self.tmpdir, "does_not_exist.token")
        try:
            with self.assertRaises(RuntimeError):
                deck_server.init_auth_token(
                    bind_host="10.77.77.2", token_file=missing_token_file
                )
            # With explicit env token, non-loopback bind succeeds
            os.environ["DECK_AUTH_TOKEN"] = "explicit-tether-token"
            tok = deck_server.init_auth_token(
                bind_host="10.77.77.2", token_file=missing_token_file
            )
            self.assertEqual(tok, "explicit-tether-token")
        finally:
            deck_server.AUTH_TOKEN = orig_tok_val
            if orig_env_tok is not None:
                os.environ["DECK_AUTH_TOKEN"] = orig_env_tok
            else:
                os.environ.pop("DECK_AUTH_TOKEN", None)

    def test_schema_validation_clock_skew_and_oversize_leave_db_unmodified(self):
        auth = {"Authorization": f"Bearer {self.token}"}
        now = time.time()

        # Malformed JSON -> 400
        st, _, _ = self._http_request("POST", "/api/fleet/ingest", body="{bad json", headers=auth)
        self.assertEqual(st, 400)

        # Non-finite JSON constant (NaN / Infinity) -> 400
        nan_body = (
            '{"node_id":"scout-01","samples":[{"ts":'
            + str(now)
            + ',"cells":[{"pci":281,"earfcn":66786,"rsrp":NaN}],"gnss":null}]}'
        )
        st, _, _ = self._http_request("POST", "/api/fleet/ingest", body=nan_body, headers=auth)
        self.assertEqual(st, 400)

        # Oversized payload (> MAX_POST_BYTES) -> 413
        # Patch MAX_POST_BYTES to a small cap so the request body fits in a single
        # TCP write and cannot race with the server closing the socket on 413.
        with mock.patch.object(deck_server, "MAX_POST_BYTES", 128):
            oversized = b" " * 256
            st, _, _ = self._http_request("POST", "/api/fleet/ingest", body=oversized, headers=auth)
            self.assertEqual(st, 413)

        bad_payloads = [
            # Empty samples list
            {"node_id": "scout-01", "samples": []},
            # Empty sample (no cells and no gnss) — zero synthetic telemetry
            {"node_id": "scout-01", "samples": [{"ts": now, "cells": [], "gnss": None}]},
            # Out-of-range latitude
            {
                "node_id": "scout-01",
                "samples": [{"ts": now, "cells": [], "gnss": {"lat": 91.5, "lon": -122.0}}],
            },
            # Out-of-range longitude
            {
                "node_id": "scout-01",
                "samples": [{"ts": now, "cells": [], "gnss": {"lat": 37.7, "lon": 181.0}}],
            },
            # Android UNAVAILABLE sentinel (2147483647) in PCI
            {
                "node_id": "scout-01",
                "samples": [{"ts": now, "cells": [{"pci": 2147483647, "earfcn": 66786}], "gnss": None}],
            },
            # Out-of-range RSRP
            {
                "node_id": "scout-01",
                "samples": [{"ts": now, "cells": [{"pci": 281, "earfcn": 66786, "rsrp": -10}], "gnss": None}],
            },
            # Unknown top-level field
            {
                "node_id": "scout-01",
                "unexpected": True,
                "samples": [{"ts": now, "cells": [{"pci": 281, "earfcn": 66786}], "gnss": None}],
            },
            # Unknown cell field
            {
                "node_id": "scout-01",
                "samples": [{"ts": now, "cells": [{"pci": 281, "bogus": 1}], "gnss": None}],
            },
            # Future clock skew beyond _FLEET_MAX_FUTURE_S
            {
                "node_id": "scout-01",
                "samples": [
                    {
                        "ts": now + deck_server._FLEET_MAX_FUTURE_S + 120.0,
                        "cells": [{"pci": 281, "earfcn": 66786}],
                        "gnss": None,
                    }
                ],
            },
            # Implausibly old timestamp beyond FLEET_INGEST_MAX_PAST_S
            {
                "node_id": "scout-01",
                "samples": [
                    {
                        "ts": now - deck_server.FLEET_INGEST_MAX_PAST_S - 3600.0,
                        "cells": [{"pci": 281, "earfcn": 66786}],
                        "gnss": None,
                    }
                ],
            },
        ]

        for bad in bad_payloads:
            st, _, _ = self._http_request("POST", "/api/fleet/ingest", body=bad, headers=auth)
            self.assertEqual(st, 400, f"Expected 400 for payload: {bad}")

        # rf.db must not have been created/modified by any rejected request
        self.assertFalse(os.path.exists(self.db_path))

    def test_atomic_persistence_idempotency_jsonl_log_and_exports(self):
        auth = {"Authorization": f"Bearer {self.token}"}
        t1 = time.time() - 30.0
        t2 = time.time() - 10.0

        batch = self._valid_batch(ts=t1, sample_id="sample-1")
        st, _, raw = self._http_request("POST", "/api/fleet/ingest", body=batch, headers=auth)
        self.assertEqual(st, 200)
        res = json.loads(raw)
        self.assertEqual(res["accepted"], 1)
        self.assertEqual(res["duplicates"], 0)
        self.assertIn("recv_ts", res)

        # Replay identical batch -> idempotent (0 accepted, 1 duplicate)
        st, _, raw2 = self._http_request("POST", "/api/fleet/ingest", body=batch, headers=auth)
        self.assertEqual(st, 200)
        res2 = json.loads(raw2)
        self.assertEqual(res2["accepted"], 0)
        self.assertEqual(res2["duplicates"], 1)

        # Partial overlap batch: sample-1 (dup) + sample-2 (new, gnss=None, null signal fields)
        batch2 = {
            "node_id": "scout-01",
            "batch_id": "batch-002",
            "samples": [
                batch["samples"][0],
                {
                    "sample_id": "sample-2",
                    "ts": t2,
                    "cells": [{"pci": 281, "earfcn": 66786, "rsrp": None, "rsrq": None}],
                    "gnss": None,
                },
            ],
        }
        st, _, raw3 = self._http_request("POST", "/api/fleet/ingest", body=batch2, headers=auth)
        self.assertEqual(st, 200)
        res3 = json.loads(raw3)
        self.assertEqual(res3["accepted"], 1)
        self.assertEqual(res3["duplicates"], 1)

        # Verify rf.db rows
        conn = sqlite3.connect(self.db_path)
        try:
            gnss_rows = conn.execute(
                "SELECT ts, lat, lon, alt, sats, cn0, node_id FROM gnss ORDER BY ts"
            ).fetchall()
            self.assertEqual(len(gnss_rows), 1)
            self.assertAlmostEqual(gnss_rows[0][1], 37.774929, places=5)
            self.assertAlmostEqual(gnss_rows[0][2], -122.419416, places=5)
            self.assertIsNone(gnss_rows[0][4])  # sats never fabricated
            self.assertIsNone(gnss_rows[0][5])  # cn0 never fabricated
            self.assertEqual(gnss_rows[0][6], "scout-01")

            cell_rows = conn.execute(
                "SELECT ts, sim, data, node_id FROM cells ORDER BY ts"
            ).fetchall()
            self.assertEqual(len(cell_rows), 2)
            first_cells = json.loads(cell_rows[0][2])
            self.assertEqual(first_cells[0]["node_id"], "scout-01")
            self.assertEqual(first_cells[0]["src"], "fleet_ingest")
            self.assertEqual(first_cells[0]["pci"], 281)
            self.assertIn("sample_ts", first_cells[0])
            self.assertIn("recv_ts", first_cells[0])

            evt_rows = conn.execute(
                "SELECT src, kind, data, node_id FROM events ORDER BY ts"
            ).fetchall()
            self.assertEqual(len(evt_rows), 2)
            self.assertEqual(evt_rows[0][0], "fleet_ingest")
            self.assertEqual(evt_rows[0][3], "scout-01")
        finally:
            conn.close()

        # Verify rotating JSONL survey log recorded exactly 2 non-duplicate samples
        with open(self.survey_log_path, "r", encoding="utf-8") as fh:
            log_lines = [json.loads(ln) for ln in fh if ln.strip()]
        self.assertEqual(len(log_lines), 2)
        self.assertEqual(log_lines[0]["node_id"], "scout-01")
        self.assertEqual(log_lines[0]["sample_id"], "sample-1")
        self.assertIn("sample_ts", log_lines[0])
        self.assertIn("recv_ts", log_lines[0])
        self.assertEqual(log_lines[1]["sample_id"], "sample-2")
        self.assertIsNone(log_lines[1]["gnss"])

        # Verify /api/export/gnss
        st, _, csv_raw = self._http_request("GET", "/api/export/gnss", headers=auth)
        self.assertEqual(st, 200)
        csv_text = csv_raw.decode("utf-8")
        self.assertIn("37.774929", csv_text)
        self.assertIn("scout-01", csv_text)

        # Verify /api/export/geojson
        st, _, geo_raw = self._http_request("GET", "/api/export/geojson", headers=auth)
        self.assertEqual(st, 200)
        geo = json.loads(geo_raw)
        self.assertEqual(geo["type"], "FeatureCollection")
        self.assertEqual(len(geo["features"]), 1)
        feat = geo["features"][0]
        self.assertEqual(feat["geometry"]["coordinates"], [-122.419416, 37.774929])
        self.assertEqual(feat["properties"]["node_id"], "scout-01")

        # Verify lte_truth()
        truth = deck_server.lte_truth(hours=24)
        self.assertGreaterEqual(truth["total_cells"], 1)
        pcis = [c["pci"] for c in truth["cells"]]
        self.assertIn(281, pcis)


class TestScoutPusherAndOfflineSync(_LiveDeckServerMixin, unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmpdir = self._td.name

    def tearDown(self):
        if getattr(self, "httpd", None) is not None:
            self._stop_deck_server()
        self._td.cleanup()

    def test_dumpsys_parsing_and_zero_synthetic_telemetry(self):
        cells = scout_pusher.parse_telephony_cells(SAMPLE_TELEPHONY_B66)
        self.assertEqual(len(cells), 2)
        serving = cells[0]
        self.assertEqual(serving["pci"], 281)
        self.assertEqual(serving["earfcn"], 66786)
        self.assertEqual(serving["band"], "B66")
        self.assertEqual(serving["mcc"], "310")
        self.assertEqual(serving["mnc"], "260")
        self.assertEqual(serving["rsrp"], -95)
        self.assertEqual(serving["rsrq"], -10)
        self.assertTrue(serving["registered"])
        # Neighbor had Android UNAVAILABLE (2147483647) -> must be None
        neighbor = cells[1]
        self.assertEqual(neighbor["pci"], 104)
        self.assertIsNone(neighbor["ci"])
        self.assertIsNone(neighbor["tac"])
        self.assertIsNone(neighbor["rssi"])
        # Local Logs PCI 499 must be ignored
        self.assertNotIn(499, [c["pci"] for c in cells])

        fixes = scout_pusher.parse_location_fixes(SAMPLE_LOCATION_A15)
        self.assertEqual(len(fixes), 2)
        best = scout_pusher.select_freshest_fix(fixes)
        self.assertEqual(best["provider"], "gps")
        self.assertAlmostEqual(best["lat"], 37.774929, places=6)
        self.assertAlmostEqual(best["lon"], -122.419416, places=6)
        self.assertAlmostEqual(best["alt_m"], 18.5, places=1)
        self.assertAlmostEqual(best["accuracy_m"], 4.2, places=1)

        # Empty dumpsys -> sample_once() returns None (no synthetic records)
        def _empty_runner(service, dumpsys_bin=None, timeout_s=15.0):
            return True, "", ""

        self.assertIsNone(scout_pusher.sample_once(dumpsys_runner=_empty_runner))

    def test_bounded_queue_fifo_rollover(self):
        qpath = os.path.join(self.tmpdir, "queue.jsonl")
        # Small cap so rollover triggers after ~2-3 samples
        q = scout_pusher.BoundedSampleQueue(qpath, max_bytes=450)
        now = time.time()
        dropped_total = 0
        for i in range(10):
            ok, dropped = q.enqueue({
                "sample_id": f"seq-{i:02d}",
                "ts": now + i,
                "cells": [{"pci": 281, "earfcn": 66786}],
                "gnss": None,
            })
            self.assertTrue(ok)
            dropped_total += dropped
            self.assertLessEqual(q.size_bytes(), 450)

        self.assertGreater(dropped_total, 0)
        samples, consumed = q.peek_batch(max_samples=50)
        self.assertEqual(consumed, len(samples))
        ids = [s["sample_id"] for s in samples]
        # Newest samples retained in FIFO order; oldest dropped
        self.assertEqual(ids[-1], "seq-09")
        self.assertNotIn("seq-00", ids)
        self.assertEqual(ids, sorted(ids))

    def test_exponential_backoff_and_413_batch_split(self):
        self.assertEqual(scout_pusher.compute_backoff_s(10.0, 1, 120.0), 10.0)
        self.assertEqual(scout_pusher.compute_backoff_s(10.0, 2, 120.0), 20.0)
        self.assertEqual(scout_pusher.compute_backoff_s(10.0, 3, 120.0), 40.0)
        self.assertEqual(scout_pusher.compute_backoff_s(10.0, 10, 120.0), 120.0)

        qpath = os.path.join(self.tmpdir, "split.jsonl")
        q = scout_pusher.BoundedSampleQueue(qpath, max_bytes=65536)
        now = time.time()
        for i in range(4):
            q.enqueue({"sample_id": f"sp-{i}", "ts": now + i, "cells": [{"pci": 281}], "gnss": None})

        seen_sizes = []

        def _split_poster(url, token, node_id, samples, timeout_s=15.0):
            seen_sizes.append(len(samples))
            if len(samples) > 2:
                return False, 413, "payload_too_large"
            return True, 200, '{"ok":true}'

        res = scout_pusher.flush_queue(
            q,
            url="http://127.0.0.1:8400/api/fleet/ingest",
            token="tok",
            node_id="scout-01",
            batch_size=4,
            poster=_split_poster,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["flushed_samples"], 4)
        self.assertEqual(seen_sizes, [4, 2, 2])
        self.assertEqual(q.count(), 0)

    def test_offline_queue_and_reconnect_flush_without_duplication(self):
        qpath = os.path.join(self.tmpdir, "offline_queue.jsonl")
        q = scout_pusher.BoundedSampleQueue(qpath, max_bytes=65536)
        now = time.time()

        def _mock_dumpsys(service, dumpsys_bin=None, timeout_s=15.0):
            if service == "telephony.registry":
                return True, SAMPLE_TELEPHONY_B66, ""
            if service == "location":
                return True, SAMPLE_LOCATION_A15, ""
            return False, "", "unknown"

        # 1. Sample 3 cycles while Ghost Deck is unreachable
        for idx in range(3):
            s = scout_pusher.sample_once(now=now - 30 + idx * 5, dumpsys_runner=_mock_dumpsys)
            self.assertIsNotNone(s)
            ok, _ = q.enqueue(s)
            self.assertTrue(ok)
        self.assertEqual(q.count(), 3)

        # Attempting flush against closed port retains all 3 samples
        dead_res = scout_pusher.flush_queue(
            q,
            url="http://127.0.0.1:1/api/fleet/ingest",
            token="reconnect-token-xyz",
            node_id="scout-walk",
            timeout_s=1.0,
        )
        self.assertFalse(dead_res["ok"])
        self.assertEqual(q.count(), 3)

        # 2. Bring Ghost Deck online and flush queued samples in order
        port = self._start_deck_server(self.tmpdir, auth_token="reconnect-token-xyz")
        url = f"http://127.0.0.1:{port}/api/fleet/ingest"

        # Keep a copy of the 3 samples to simulate a post-ack retry / duplicate delivery
        queued_copy, _ = q.peek_batch(max_samples=10)

        flush_res = scout_pusher.flush_queue(
            q,
            url=url,
            token="reconnect-token-xyz",
            node_id="scout-walk",
            batch_size=2,
        )
        self.assertTrue(flush_res["ok"])
        self.assertEqual(flush_res["flushed_samples"], 3)
        self.assertEqual(flush_res["batches"], 2)
        self.assertEqual(q.count(), 0)

        # 3. Re-sending the same samples produces zero duplication in rf.db
        ok_dup, st_dup, body_dup = scout_pusher.post_batch(
            url, "reconnect-token-xyz", "scout-walk", queued_copy
        )
        self.assertTrue(ok_dup)
        self.assertEqual(st_dup, 200)
        dup_json = json.loads(body_dup)
        self.assertEqual(dup_json["accepted"], 0)
        self.assertEqual(dup_json["duplicates"], 3)

        conn = sqlite3.connect(self.db_path)
        try:
            gnss_n = conn.execute("SELECT COUNT(*) FROM gnss WHERE node_id='scout-walk'").fetchone()[0]
            cells_n = conn.execute("SELECT COUNT(*) FROM cells WHERE node_id='scout-walk'").fetchone()[0]
            self.assertEqual(gnss_n, 3)
            self.assertEqual(cells_n, 3)
        finally:
            conn.close()

        # Verify exported GeoJSON + lte_truth reflect the flushed offline survey
        st, _, geo_raw = self._http_request(
            "GET",
            "/api/export/geojson?node_id=scout-walk",
            headers={"Authorization": "Bearer reconnect-token-xyz"},
        )
        self.assertEqual(st, 200)
        geo = json.loads(geo_raw)
        self.assertEqual(len(geo["features"]), 3)

        truth = deck_server.lte_truth(hours=24)
        self.assertIn(281, [c["pci"] for c in truth["cells"]])


if __name__ == "__main__":
    unittest.main()
