#!/usr/bin/env python3
"""Unit, isolation, and browser tests for GET /api/rfmap and /map/ RF MAP overlay."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

REPO_ROOT = Path(__file__).resolve().parent.parent
DECK_DIR = REPO_ROOT / "deck"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(DECK_DIR) not in sys.path:
    sys.path.insert(0, str(DECK_DIR))

import deck_server
from deck.lab.rfmap import gates as rfmap_gates
from deck.lab.rfmap.floorplan import APAnchor, FloorplanConfig, Point3D, ROOM_IDS
from deck.lab.rfmap.model import (
    RoomOccupancyScorer,
    build_quiet_baseline,
    build_room_profile,
)
from deck.lab.runtime import write_json_atomic


def _build_5room_fixture():
    """Build deterministic calibration for 5 rooms (3 rooms remain uncalibrated)."""
    fp = FloorplanConfig.default()
    calibrated_ids = ("kitchen", "dining_room", "hallway", "bedroom", "living_room")
    bssids = [f"aa:bb:cc:dd:ee:{i + 1:02x}" for i in range(len(calibrated_ids))]
    quiet_frames = [
        {"bssids": {b: -60.0 + ((s % 3) - 1) * 0.15 for b in bssids}}
        for s in range(6)
    ]
    quiet = build_quiet_baseline(quiet_frames)
    ap_anchors = {}
    rooms_cal = {}
    for idx, rid in enumerate(calibrated_ids):
        room = fp.get_room(rid)
        assert room is not None
        c = room.centroid_m
        ap_anchors[bssids[idx]] = APAnchor(
            bssid=bssids[idx],
            position=Point3D(x=c.x, y=c.y, z=2.2),
            freq_mhz=2437.0,
            label=rid,
        )
        room_frames = []
        for s in range(6):
            row = {b: -60.0 for b in bssids}
            row[bssids[idx]] = -60.0 + (7.5 if s % 2 == 0 else -7.5)
            room_frames.append({"bssids": row})
        rooms_cal[rid] = build_room_profile(
            rid,
            room_frames,
            quiet,
            tablet_anchor=fp.tablet_anchor.to_dict(),
            ceiling_z_m=fp.ceiling_z_m,
        )
    fp_with_aps = FloorplanConfig.default(ap_anchors=ap_anchors)
    cal = {
        "schema_version": 1,
        "floorplan": fp_with_aps.to_dict(),
        "quiet_baseline": quiet,
        "rooms": rooms_cal,
    }
    return fp_with_aps, cal, bssids


class _MockHAHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/api/states":
            payload = [
                {
                    "entity_id": "light.living_room_lr1",
                    "state": "off",
                    "attributes": {"friendly_name": "Living 1"},
                },
                {
                    "entity_id": "light.kitchen_ki1",
                    "state": "off",
                    "attributes": {"friendly_name": "Kitchen 1"},
                },
            ]
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        self.send_response(404)
        self.end_headers()


class TestRfmapApiContract(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="rfmap_api_test_"))
        self._orig_rfmap_dir = deck_server.RFMAP_OUT_DIR
        deck_server.RFMAP_OUT_DIR = self.tmpdir
        deck_server.invalidate_rfmap_cache()

    def tearDown(self) -> None:
        deck_server.RFMAP_OUT_DIR = self._orig_rfmap_dir
        deck_server.invalidate_rfmap_cache()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_missing_state_returns_zero_mock_standby(self) -> None:
        snap = deck_server.get_rfmap_snapshot(now=1_750_000_000.0)
        self.assertTrue(snap["ok"])
        self.assertEqual(snap["overall_state"], "STANDBY")
        self.assertEqual(snap["reason"], "UNCALIBRATED")
        self.assertFalse(snap["graduation_ready"])
        self.assertEqual(snap["calibrated_rooms"], 0)
        self.assertEqual(snap["total_rooms"], 8)
        self.assertIsNone(snap["sample_age_s"])
        self.assertIsNone(snap["active_room"])
        self.assertEqual([r["room_id"] for r in snap["rooms"]], list(ROOM_IDS))
        for room in snap["rooms"]:
            self.assertEqual(room["state"], "STANDBY")
            self.assertIsNone(room["probability"])
            self.assertIsNone(room["volume_confidence"])
        gates_by_num = {g["gate"]: g for g in snap["gates"]}
        self.assertEqual(gates_by_num[1]["status"], "PASS")
        self.assertEqual(gates_by_num[2]["status"], "PENDING")
        self.assertEqual(gates_by_num[3]["status"], "PENDING")
        self.assertEqual(gates_by_num[4]["status"], "BLOCKED")

    def test_malformed_state_returns_zero_mock_standby(self) -> None:
        (self.tmpdir / "occupancy_state.json").write_text("{not valid json", encoding="utf-8")
        snap = deck_server.get_rfmap_snapshot(now=1_750_000_000.0)
        self.assertEqual(snap["overall_state"], "STANDBY")
        self.assertEqual(snap["reason"], "MALFORMED_STATE")
        self.assertIsNone(snap["sample_age_s"])
        self.assertEqual(len(snap["rooms"]), 8)
        for room in snap["rooms"]:
            self.assertEqual(room["state"], "STANDBY")
            self.assertIsNone(room["probability"])
            self.assertIsNone(room["volume_confidence"])

    def test_gate_blocked_enforces_standby_even_with_fresh_state(self) -> None:
        now = 1_750_000_000.0
        fp, cal, bssids = _build_5room_fixture()
        write_json_atomic(self.tmpdir / "room_calibration.json", cal)
        scorer = RoomOccupancyScorer(floorplan=fp, calibration=cal)
        obs = {b: {"rssi_dbm": -60.0, "variance_dbm2": 0.02} for b in bssids}
        obs[bssids[4]] = {"rssi_dbm": -52.5, "variance_dbm2": 32.0}  # living_room
        state = scorer.score(obs, sample_ts=now - 1.5, now=now)
        write_json_atomic(self.tmpdir / "occupancy_state.json", state)
        # No latest_soak.json -> Gate 3 PENDING -> Gate 4 BLOCKED

        snap = deck_server.get_rfmap_snapshot(now=now)
        self.assertFalse(snap["graduation_ready"])
        self.assertEqual(snap["overall_state"], "STANDBY")
        self.assertEqual(snap["reason"], "GATE_BLOCKED")
        self.assertEqual(snap["calibrated_rooms"], 5)
        self.assertAlmostEqual(snap["sample_age_s"], 1.5, places=2)
        self.assertIsNone(snap["active_room"])
        for room in snap["rooms"]:
            self.assertEqual(room["state"], "STANDBY")
            self.assertIsNone(room["probability"])
            self.assertIsNone(room["volume_confidence"])

    def test_stale_state_enforces_standby_even_when_gates_pass(self) -> None:
        now = 1_750_000_000.0
        fp, cal, bssids = _build_5room_fixture()
        write_json_atomic(self.tmpdir / "room_calibration.json", cal)
        scorer = RoomOccupancyScorer(floorplan=fp, calibration=cal)
        obs = {b: {"rssi_dbm": -60.0, "variance_dbm2": 0.02} for b in bssids}
        obs[bssids[4]] = {"rssi_dbm": -52.5, "variance_dbm2": 32.0}
        state = scorer.score(obs, sample_ts=now - 1.0, now=now)
        write_json_atomic(self.tmpdir / "occupancy_state.json", state)
        write_json_atomic(
            self.tmpdir / "latest_soak.json",
            {
                "status": "PASS",
                "duration_nominal_sec": 1200.0,
                "elapsed_sec": 1205.0,
                "peak_total_rss_mb": 190.0,
                "new_oom_events": [],
                "production_restarts": 0,
            },
        )

        # Fresh at t=now -> OCCUPIED
        fresh = deck_server.get_rfmap_snapshot(now=now)
        self.assertTrue(fresh["graduation_ready"])
        self.assertEqual(fresh["overall_state"], "OCCUPIED")
        self.assertEqual(fresh["active_room"], "living_room")

        # Advance wall clock past 30s staleness without touching files
        stale = deck_server.get_rfmap_snapshot(now=now + 45.0)
        self.assertEqual(stale["overall_state"], "STANDBY")
        self.assertEqual(stale["reason"], "STALE_RF_INPUT")
        self.assertIsNone(stale["active_room"])
        for room in stale["rooms"]:
            self.assertEqual(room["state"], "STANDBY")
            self.assertIsNone(room["probability"])
            self.assertIsNone(room["volume_confidence"])

    def test_graduated_live_state_keeps_uncalibrated_rooms_in_standby(self) -> None:
        now = 1_750_000_000.0
        fp, cal, bssids = _build_5room_fixture()
        write_json_atomic(self.tmpdir / "room_calibration.json", cal)
        scorer = RoomOccupancyScorer(floorplan=fp, calibration=cal)
        obs = {b: {"rssi_dbm": -60.0, "variance_dbm2": 0.02} for b in bssids}
        obs[bssids[4]] = {"rssi_dbm": -52.5, "variance_dbm2": 32.0}
        state = scorer.score(obs, sample_ts=now - 1.4, now=now)
        write_json_atomic(self.tmpdir / "occupancy_state.json", state)
        write_json_atomic(
            self.tmpdir / "latest_soak.json",
            {
                "status": "PASS",
                "duration_nominal_sec": 1200.0,
                "elapsed_sec": 1205.0,
                "peak_total_rss_mb": 195.0,
                "new_oom_events": [],
                "production_restarts": 0,
            },
        )

        snap = deck_server.get_rfmap_snapshot(now=now)
        self.assertTrue(snap["graduation_ready"])
        self.assertEqual(snap["overall_state"], "OCCUPIED")
        self.assertEqual(snap["active_room"], "living_room")
        self.assertEqual(snap["calibrated_rooms"], 5)
        self.assertAlmostEqual(snap["sample_age_s"], 1.4, places=2)

        by_id = {r["room_id"]: r for r in snap["rooms"]}
        self.assertEqual(by_id["living_room"]["state"], "OCCUPIED")
        self.assertIsNotNone(by_id["living_room"]["probability"])
        self.assertIsNotNone(by_id["living_room"]["volume_confidence"])
        for uncal_id in ("closet", "bathroom", "patio"):
            self.assertEqual(by_id[uncal_id]["state"], "STANDBY")
            self.assertIsNone(by_id[uncal_id]["probability"])
            self.assertIsNone(by_id[uncal_id]["volume_confidence"])

    def test_cache_avoids_repeated_gate_evaluation_when_files_unchanged(self) -> None:
        now = 1_750_000_000.0
        with mock.patch.object(
            rfmap_gates, "evaluate_all_gates", wraps=rfmap_gates.evaluate_all_gates
        ) as eval_spy:
            deck_server.get_rfmap_snapshot(now=now)
            deck_server.get_rfmap_snapshot(now=now + 1.0)
            self.assertEqual(eval_spy.call_count, 1)

    def _write_graduated_fixture(self, now: float, sample_ts: float | None = None, state_ts: float | None = None) -> None:
        fp, cal, bssids = _build_5room_fixture()
        write_json_atomic(self.tmpdir / "room_calibration.json", cal)
        scorer = RoomOccupancyScorer(floorplan=fp, calibration=cal)
        obs = {b: {"rssi_dbm": -60.0, "variance_dbm2": 0.02} for b in bssids}
        obs[bssids[4]] = {"rssi_dbm": -52.5, "variance_dbm2": 32.0}
        s_ts = (now - 1.0) if sample_ts is None else sample_ts
        t_ts = now if state_ts is None else state_ts
        state = scorer.score(obs, sample_ts=s_ts, now=t_ts)
        write_json_atomic(self.tmpdir / "occupancy_state.json", state)
        write_json_atomic(
            self.tmpdir / "latest_soak.json",
            {
                "status": "PASS",
                "duration_nominal_sec": 1200.0,
                "elapsed_sec": 1205.0,
                "peak_total_rss_mb": 190.0,
                "new_oom_events": [],
                "production_restarts": 0,
            },
        )

    def test_4s_poll_crossing_stale_boundary_invalidates_cached_gates(self) -> None:
        base_now = 1_750_000_000.0
        self._write_graduated_fixture(base_now, sample_ts=base_now - 1.0, state_ts=base_now)

        with mock.patch.object(
            rfmap_gates, "evaluate_all_gates", wraps=rfmap_gates.evaluate_all_gates
        ) as eval_spy:
            # 29s sample age: fresh (< 30s)
            fresh = deck_server.get_rfmap_snapshot(now=base_now + 28.0)
            self.assertEqual(fresh["overall_state"], "OCCUPIED")
            self.assertTrue(fresh["graduation_ready"])
            fresh_gates = {g["gate"]: g for g in fresh["gates"]}
            self.assertEqual(fresh_gates[2]["status"], "PASS")
            self.assertEqual(fresh_gates[4]["status"], "READY")
            self.assertEqual(eval_spy.call_count, 1)

            # 4s later (within 5s RFMAP_CACHE_TTL_S): sample age 33s > 30s -> must invalidate
            stale = deck_server.get_rfmap_snapshot(now=base_now + 32.0)
            self.assertEqual(eval_spy.call_count, 2)
            self.assertEqual(stale["overall_state"], "STANDBY")
            self.assertEqual(stale["reason"], "STALE_RF_INPUT")
            self.assertFalse(stale["graduation_ready"])
            stale_gates = {g["gate"]: g for g in stale["gates"]}
            self.assertEqual(stale_gates[2]["status"], "FAIL")
            self.assertEqual(stale_gates[4]["status"], "BLOCKED")

            # Verify cached result matches uncached evaluation
            deck_server.invalidate_rfmap_cache()
            uncached = deck_server.get_rfmap_snapshot(now=base_now + 32.0)
            self.assertEqual(stale, uncached)

    def test_max_stale_s_override_does_not_collide_in_cache(self) -> None:
        base_now = 1_750_000_000.0
        self._write_graduated_fixture(base_now, sample_ts=base_now - 1.0, state_ts=base_now)

        with mock.patch.object(
            rfmap_gates, "evaluate_all_gates", wraps=rfmap_gates.evaluate_all_gates
        ) as eval_spy:
            # At +15s, age is 16s: fresh under 30s limit, stale under 10s limit
            snap_30 = deck_server.get_rfmap_snapshot(now=base_now + 15.0, max_stale_s=30.0)
            self.assertEqual(snap_30["overall_state"], "OCCUPIED")
            self.assertTrue(snap_30["graduation_ready"])
            self.assertEqual(eval_spy.call_count, 1)

            snap_10 = deck_server.get_rfmap_snapshot(now=base_now + 15.0, max_stale_s=10.0)
            self.assertEqual(eval_spy.call_count, 2)
            self.assertEqual(snap_10["overall_state"], "STANDBY")
            self.assertEqual(snap_10["reason"], "STALE_RF_INPUT")
            self.assertFalse(snap_10["graduation_ready"])
            gates_10 = {g["gate"]: g for g in snap_10["gates"]}
            self.assertEqual(gates_10[2]["status"], "FAIL")
            self.assertEqual(gates_10[4]["status"], "BLOCKED")

    def test_state_ts_expiry_transition_invalidates_cache(self) -> None:
        base_now = 1_750_000_000.0
        # sample_ts is 4s older than ts so sample_ts goes stale before ts
        self._write_graduated_fixture(base_now, sample_ts=base_now - 4.0, state_ts=base_now)

        with mock.patch.object(
            rfmap_gates, "evaluate_all_gates", wraps=rfmap_gates.evaluate_all_gates
        ) as eval_spy:
            # At +29s: sample_ts age is 33s (stale), ts age is 29s (still fresh)
            first = deck_server.get_rfmap_snapshot(now=base_now + 29.0)
            self.assertEqual(eval_spy.call_count, 1)
            g2_first = {g["gate"]: g for g in first["gates"]}[2]
            self.assertEqual(g2_first["status"], "FAIL")
            self.assertIn("sample_ts is stale", g2_first["reason"])
            self.assertNotIn("occupancy_state ts is stale", g2_first["reason"])

            # 2s later (within 5s TTL): ts age is 31s (> 30s) -> must re-evaluate
            second = deck_server.get_rfmap_snapshot(now=base_now + 31.0)
            self.assertEqual(eval_spy.call_count, 2)
            g2_second = {g["gate"]: g for g in second["gates"]}[2]
            self.assertEqual(g2_second["status"], "FAIL")
            self.assertIn("occupancy_state ts is stale", g2_second["reason"])

    def test_backward_clock_and_future_skew_transitions_invalidate_cache(self) -> None:
        base_now = 1_750_000_000.0
        self._write_graduated_fixture(base_now, sample_ts=base_now, state_ts=base_now)

        with mock.patch.object(
            rfmap_gates, "evaluate_all_gates", wraps=rfmap_gates.evaluate_all_gates
        ) as eval_spy:
            # Stale at +31s, then clock steps backward 3s to +28s (fresh again)
            stale = deck_server.get_rfmap_snapshot(now=base_now + 31.0)
            self.assertFalse(stale["graduation_ready"])
            self.assertEqual(stale["reason"], "STALE_RF_INPUT")
            self.assertEqual(eval_spy.call_count, 1)

            recovered = deck_server.get_rfmap_snapshot(now=base_now + 28.0)
            self.assertEqual(eval_spy.call_count, 2)
            self.assertTrue(recovered["graduation_ready"])
            self.assertEqual(recovered["overall_state"], "OCCUPIED")

            # Crossing -RFMAP_FUTURE_SKEW_S (-5s) within 5s TTL
            deck_server.invalidate_rfmap_cache()
            near_skew = deck_server.get_rfmap_snapshot(now=base_now - 4.0)
            self.assertEqual(near_skew["overall_state"], "OCCUPIED")
            self.assertEqual(eval_spy.call_count, 3)

            skewed = deck_server.get_rfmap_snapshot(now=base_now - 6.0)
            self.assertEqual(eval_spy.call_count, 4)
            self.assertEqual(skewed["overall_state"], "STANDBY")
            self.assertEqual(skewed["reason"], "STALE_RF_INPUT")

            # Crossing -stale_limit (-30s) within 5s TTL triggers Gate 2 future-skew FAIL
            deck_server.invalidate_rfmap_cache()
            before_gate_skew = deck_server.get_rfmap_snapshot(now=base_now - 29.0)
            self.assertTrue(before_gate_skew["graduation_ready"])
            self.assertEqual(eval_spy.call_count, 5)

            after_gate_skew = deck_server.get_rfmap_snapshot(now=base_now - 31.0)
            self.assertEqual(eval_spy.call_count, 6)
            self.assertFalse(after_gate_skew["graduation_ready"])
            g2_skew = {g["gate"]: g for g in after_gate_skew["gates"]}[2]
            self.assertEqual(g2_skew["status"], "FAIL")

    def test_steady_state_cache_reuse_in_fresh_stale_and_malformed_states(self) -> None:
        base_now = 1_750_000_000.0
        self._write_graduated_fixture(base_now, sample_ts=base_now - 1.0, state_ts=base_now)

        with mock.patch.object(
            rfmap_gates, "evaluate_all_gates", wraps=rfmap_gates.evaluate_all_gates
        ) as eval_spy:
            # Steady fresh period (within 5s TTL) reuses cache
            deck_server.get_rfmap_snapshot(now=base_now + 1.0)
            deck_server.get_rfmap_snapshot(now=base_now + 4.0)
            self.assertEqual(eval_spy.call_count, 1)

            # Steady stale period (both sample_ts and ts already > 30s) reuses cache
            deck_server.get_rfmap_snapshot(now=base_now + 35.0)
            deck_server.get_rfmap_snapshot(now=base_now + 38.0)
            self.assertEqual(eval_spy.call_count, 2)

            # Malformed state (state_raw is None) reuses cache within 5s TTL
            (self.tmpdir / "occupancy_state.json").write_text("{bad json", encoding="utf-8")
            deck_server.get_rfmap_snapshot(now=base_now + 40.0)
            deck_server.get_rfmap_snapshot(now=base_now + 43.0)
            self.assertEqual(eval_spy.call_count, 3)

            # Dict lacking finite sample_ts and ts also reuses cache within 5s TTL
            write_json_atomic(self.tmpdir / "occupancy_state.json", {"overall_state": "STANDBY"})
            deck_server.get_rfmap_snapshot(now=base_now + 50.0)
            deck_server.get_rfmap_snapshot(now=base_now + 53.0)
            self.assertEqual(eval_spy.call_count, 4)


class TestRfmapHttpAndIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="rfmap_http_test_"))
        self._orig_rfmap_dir = deck_server.RFMAP_OUT_DIR
        self._orig_ha_url = deck_server.HA_URL
        self._orig_auth_tok = deck_server.AUTH_TOKEN
        deck_server.RFMAP_OUT_DIR = self.tmpdir
        deck_server.invalidate_rfmap_cache()
        deck_server.AUTH_TOKEN = "test-rfmap-token-1234567890"

        self.ha_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockHAHandler)
        self.ha_port = self.ha_srv.server_address[1]
        self.ha_thread = threading.Thread(target=self.ha_srv.serve_forever, daemon=True)
        self.ha_thread.start()
        deck_server.HA_URL = f"http://127.0.0.1:{self.ha_port}"

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.srv.server_address[1]
        self.srv_thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.srv_thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.ha_srv.shutdown()
        self.ha_srv.server_close()
        deck_server.RFMAP_OUT_DIR = self._orig_rfmap_dir
        deck_server.HA_URL = self._orig_ha_url
        deck_server.AUTH_TOKEN = self._orig_auth_tok
        deck_server.invalidate_rfmap_cache()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path: str, auth: bool = True):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}")
        if auth:
            req.add_header("Authorization", f"Bearer {deck_server.AUTH_TOKEN}")
        return urllib.request.urlopen(req, timeout=5)

    def test_rfmap_http_requires_auth_and_returns_200_json(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get("/api/rfmap", auth=False)
        self.assertEqual(ctx.exception.code, 401)

        with self._get("/api/rfmap", auth=True) as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(data["overall_state"], "STANDBY")
        self.assertEqual(len(data["rooms"]), 8)

    def test_stage2_and_ha_proxy_non_interference(self) -> None:
        with self._get("/api/stage2", auth=True) as resp:
            self.assertEqual(resp.status, 200)
            s2 = json.loads(resp.read().decode("utf-8"))
        self.assertNotIn("rfmap", s2)
        self.assertNotIn("rfmap_occupancy", s2)

        with mock.patch.object(deck_server, "_read_ha_token", return_value="fake-ha-tok"):
            with self._get("/ham/api/states", auth=True) as resp:
                self.assertEqual(resp.status, 200)
                states = json.loads(resp.read().decode("utf-8"))
            self.assertIsInstance(states, list)
            self.assertEqual(len(states), 2)

    def test_gate1_isolation_passes_and_rejects_stage2_leak(self) -> None:
        g1 = rfmap_gates.evaluate_gate_1(self.tmpdir, repo_root=REPO_ROOT)
        self.assertEqual(g1["status"], "PASS")
        self.assertEqual(g1["isolation_violations"], [])

        # Injecting an rfmap reference into /api/stage2 in a temp repo must fail Gate 1
        fake_repo = self.tmpdir / "fake_repo"
        (fake_repo / "deck").mkdir(parents=True)
        shutil.copy2(REPO_ROOT / "deck" / "amap_es56.js", fake_repo / "deck" / "amap_es56.js")
        bad_server = (REPO_ROOT / "deck" / "deck_server.py").read_text(encoding="utf-8")
        bad_server = bad_server.replace(
            'elif path_only == "/api/stage2":',
            'elif path_only == "/api/stage2":  # occupancy_state.json leak',
            1,
        )
        (fake_repo / "deck" / "deck_server.py").write_text(bad_server, encoding="utf-8")
        g1_bad = rfmap_gates.evaluate_gate_1(self.tmpdir, repo_root=fake_repo)
        self.assertEqual(g1_bad["status"], "FAIL")
        self.assertTrue(g1_bad["isolation_violations"])

    def test_chrome56_es5_and_css_guards_for_rfmap_overlay(self) -> None:
        js = (REPO_ROOT / "deck" / "amap_es56.js").read_text(encoding="utf-8")
        m = re.search(r"  _rfmapClearTimer\(\).*?  bindHeader\(\)", js, re.DOTALL)
        self.assertIsNotNone(m, "Expected RFMap methods block in deck/amap_es56.js")
        rfmap_block = m.group(0)
        self.assertIsNone(re.search(r"\b(let|const|async|await)\b", rfmap_block))
        self.assertNotIn("=>", rfmap_block)
        self.assertNotIn("`", rfmap_block)
        self.assertNotIn("ResizeObserver", rfmap_block)

        css_m = re.search(r"\.amap button\.rfmap-btn\{.*?\.amap \.rfmap-note\{[^}]*\}", js, re.DOTALL)
        self.assertIsNotNone(css_m, "Expected RFMap CSS rules in deck/amap_es56.js")
        rfmap_css = css_m.group(0)
        self.assertIsNone(re.search(r"(?<![a-zA-Z-])gap\s*:", rfmap_css))
        self.assertNotIn("display:grid", rfmap_css.replace(" ", ""))
        self.assertNotIn("inset:", rfmap_css)
        self.assertNotIn(":focus-visible", rfmap_css)


@unittest.skipUnless(sync_playwright is not None, "playwright is not installed")
class TestRfmapOverlayBrowser(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="rfmap_pw_test_"))
        self._orig_rfmap_dir = deck_server.RFMAP_OUT_DIR
        self._orig_ha_url = deck_server.HA_URL
        self._orig_auth_tok = deck_server.AUTH_TOKEN
        deck_server.RFMAP_OUT_DIR = self.tmpdir
        deck_server.invalidate_rfmap_cache()
        deck_server.AUTH_TOKEN = "pw-rfmap-token-1234567890"
        self._ha_tok_patch = mock.patch.object(deck_server, "_read_ha_token", return_value="fake-ha-tok")
        self._ha_tok_patch.start()
        self.addCleanup(self._ha_tok_patch.stop)

        self.ha_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockHAHandler)
        self.ha_port = self.ha_srv.server_address[1]
        self.ha_thread = threading.Thread(target=self.ha_srv.serve_forever, daemon=True)
        self.ha_thread.start()
        deck_server.HA_URL = f"http://127.0.0.1:{self.ha_port}"

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.srv.server_address[1]
        self.srv_thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.srv_thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.ha_srv.shutdown()
        self.ha_srv.server_close()
        deck_server.RFMAP_OUT_DIR = self._orig_rfmap_dir
        deck_server.HA_URL = self._orig_ha_url
        deck_server.AUTH_TOKEN = self._orig_auth_tok
        deck_server.invalidate_rfmap_cache()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_kiosk_rfmap_toggle_standby_and_active_overlay(self) -> None:
        console_errors = []
        page_errors = []
        rfmap_requests = []

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 800})
            page = context.new_page()
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on("request", lambda req: rfmap_requests.append(req.url) if "/api/rfmap" in req.url else None)

            page.goto(f"http://127.0.0.1:{self.port}/map/?kiosk=1", wait_until="domcontentloaded")
            page.wait_for_selector("#bRfmap", timeout=10000)

            # Off by default: no /api/rfmap requests, panel hidden, SVG overlay hidden
            self.assertEqual(page.get_attribute("#bRfmap", "aria-pressed"), "false")
            self.assertTrue(page.eval_on_selector("#rfmapPanel", "el => el.classList.contains('hide')"))
            self.assertEqual(page.get_attribute("#gRfmap", "display"), "none")
            self.assertEqual(len(rfmap_requests), 0)

            # Toggle ON -> STANDBY state
            page.click("#bRfmap")
            page.wait_for_function(
                "() => { var el = document.querySelector('#rfmapPanel'); return el && !el.classList.contains('hide') && el.textContent.indexOf('G1 PASS') !== -1; }",
                timeout=10000,
            )
            self.assertEqual(page.get_attribute("#bRfmap", "aria-pressed"), "true")
            panel_txt = page.text_content("#rfmapPanel")
            self.assertIn("STANDBY (UNCALIBRATED)", panel_txt)
            self.assertIn("0/8 ROOMS CALIBRATED", panel_txt)
            self.assertIn("G4 BLOCKED", panel_txt)
            standby_polys = page.locator("#gRfmap polygon.rfmap-poly.st-standby").count()
            self.assertEqual(standby_polys, 8)

            # Transition to graduated 5/8 active fixture and toggle off/on to fetch fresh state
            now = time.time()
            fp, cal, bssids = _build_5room_fixture()
            write_json_atomic(self.tmpdir / "room_calibration.json", cal)
            scorer = RoomOccupancyScorer(floorplan=fp, calibration=cal)
            obs = {b: {"rssi_dbm": -60.0, "variance_dbm2": 0.02} for b in bssids}
            obs[bssids[4]] = {"rssi_dbm": -52.5, "variance_dbm2": 32.0}
            state = scorer.score(obs, sample_ts=now - 1.2, now=now)
            write_json_atomic(self.tmpdir / "occupancy_state.json", state)
            write_json_atomic(
                self.tmpdir / "latest_soak.json",
                {
                    "status": "PASS",
                    "duration_nominal_sec": 1200.0,
                    "elapsed_sec": 1205.0,
                    "peak_total_rss_mb": 195.0,
                    "new_oom_events": [],
                    "production_restarts": 0,
                },
            )
            deck_server.invalidate_rfmap_cache()

            page.click("#bRfmap")  # OFF
            page.click("#bRfmap")  # ON (immediate poll)
            page.wait_for_function(
                "() => { var el = document.querySelector('#rfmapPanel'); return el && el.textContent.indexOf('OCCUPIED') !== -1; }",
                timeout=10000,
            )
            active_txt = page.text_content("#rfmapPanel")
            self.assertIn("OCCUPIED · LIVING ROOM", active_txt)
            self.assertIn("5/8 ROOMS CALIBRATED", active_txt)
            self.assertIn("G4 READY", active_txt)
            self.assertEqual(page.locator("#gRfmap polygon.rfmap-poly.st-occupied").count(), 1)
            self.assertEqual(page.locator("#gRfmap polygon.rfmap-poly.st-quiet").count(), 4)
            self.assertEqual(page.locator("#gRfmap polygon.rfmap-poly.st-standby").count(), 3)

            # Toggle OFF -> hides cleanly
            page.click("#bRfmap")
            self.assertEqual(page.get_attribute("#bRfmap", "aria-pressed"), "false")
            self.assertTrue(page.eval_on_selector("#rfmapPanel", "el => el.classList.contains('hide')"))
            self.assertEqual(page.get_attribute("#gRfmap", "display"), "none")

            browser.close()

        self.assertEqual(console_errors, [], f"Unexpected console errors: {console_errors}")
        self.assertEqual(page_errors, [], f"Unexpected page errors: {page_errors}")


if __name__ == "__main__":
    unittest.main()
