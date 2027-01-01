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


def _build_custom_floorplan_fixture(room_specs, active_idx=0):
    """Build deterministic calibrated floorplan, state, and soak fixture for custom rooms."""
    raw_fp = {
        "meta": {
            "name": f"Custom {len(room_specs)}-Room",
            "planRev": 20261201,
            "grid": 25,
            "units_per_meter": 100.0,
            "ceiling_z_m": 2.6,
        },
        "tablet_anchor": {"x": 4.0, "y": 3.0, "z": 0.9},
        "rooms": [
            {"id": rid, "name": name, "p": poly}
            for rid, name, poly in room_specs
        ],
    }
    base_fp = FloorplanConfig.from_dict(raw_fp)
    bssids = [f"10:20:30:40:50:{i + 1:02x}" for i in range(len(room_specs))]
    quiet_frames = [
        {"bssids": {b: -62.0 + ((s % 3) - 1) * 0.15 for b in bssids}}
        for s in range(6)
    ]
    quiet = build_quiet_baseline(quiet_frames)
    ap_anchors = {}
    rooms_cal = {}
    for idx, (rid, _name, _poly) in enumerate(room_specs):
        room = base_fp.get_room(rid)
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
            row = {b: -62.0 for b in bssids}
            row[bssids[idx]] = -62.0 + (7.5 if s % 2 == 0 else -7.5)
            room_frames.append({"bssids": row})
        rooms_cal[rid] = build_room_profile(
            rid,
            room_frames,
            quiet,
            tablet_anchor=base_fp.tablet_anchor.to_dict(),
            ceiling_z_m=base_fp.ceiling_z_m,
        )
    raw_fp["ap_anchors"] = {
        bssid: ap.to_dict() for bssid, ap in ap_anchors.items()
    }
    fp_with_aps = FloorplanConfig.from_dict(raw_fp)
    cal = {
        "schema_version": 1,
        "floorplan": fp_with_aps.to_dict(),
        "quiet_baseline": quiet,
        "rooms": rooms_cal,
    }
    obs = {b: {"rssi_dbm": -62.0, "variance_dbm2": 0.02} for b in bssids}
    obs[bssids[active_idx]] = {"rssi_dbm": -54.5, "variance_dbm2": 32.0}
    soak = {
        "status": "PASS",
        "duration_nominal_sec": 1200.0,
        "elapsed_sec": 1205.0,
        "peak_total_rss_mb": 195.0,
        "new_oom_events": [],
        "production_restarts": 0,
    }
    return fp_with_aps, cal, bssids, obs, soak


def _two_room_specs():
    return [
        ("studio", "Studio", [[50, 50], [650, 50], [650, 700], [50, 700]]),
        ("office", "Office", [[650, 50], [1300, 50], [1300, 700], [650, 700]]),
    ]


def _ten_room_specs():
    specs = []
    for idx in range(10):
        col = idx % 5
        row = idx // 5
        x0 = 50 + col * 250
        y0 = 50 + row * 350
        specs.append(
            (
                f"zone_{idx + 1}",
                f"Zone {idx + 1}",
                [[x0, y0], [x0 + 250, y0], [x0 + 250, y0 + 350], [x0, y0 + 350]],
            )
        )
    return specs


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

    def test_custom_2room_and_10room_calibrated_floorplans_return_live_occupancy_and_polygons(self) -> None:
        now = 1_750_000_000.0
        for specs, expected_active in (
            (_two_room_specs(), "studio"),
            (_ten_room_specs(), "zone_1"),
        ):
            with self.subTest(room_count=len(specs)):
                out_dir = self.tmpdir / f"custom_{len(specs)}"
                out_dir.mkdir(parents=True, exist_ok=True)
                fp, cal, _bssids, obs, soak = _build_custom_floorplan_fixture(specs, active_idx=0)
                write_json_atomic(out_dir / "room_calibration.json", cal)
                scorer = RoomOccupancyScorer(floorplan=fp, calibration=cal)
                state = scorer.score(obs, sample_ts=now - 1.2, now=now)
                write_json_atomic(out_dir / "occupancy_state.json", state)
                write_json_atomic(out_dir / "latest_soak.json", soak)
                deck_server.invalidate_rfmap_cache()

                snap = deck_server.get_rfmap_snapshot(now=now, out_dir=out_dir)
                self.assertTrue(snap["graduation_ready"])
                self.assertEqual(snap["overall_state"], "OCCUPIED")
                self.assertEqual(snap["reason"], "OK")
                self.assertEqual(snap["active_room"], expected_active)
                self.assertEqual(snap["calibrated_rooms"], len(specs))
                self.assertEqual(snap["total_rooms"], len(specs))
                self.assertEqual([r["room_id"] for r in snap["rooms"]], [s[0] for s in specs])
                by_id = {r["room_id"]: r for r in snap["rooms"]}
                self.assertEqual(by_id[expected_active]["state"], "OCCUPIED")
                self.assertIsNotNone(by_id[expected_active]["probability"])
                for rid, name, expected_poly in specs:
                    room = by_id[rid]
                    self.assertEqual(room["name"], name)
                    self.assertIn(room["state"], ("OCCUPIED", "QUIET"))
                    self.assertIn("p", room)
                    self.assertEqual(
                        room["p"],
                        [[float(pt[0]), float(pt[1])] for pt in expected_poly],
                    )

    def test_standby_fallback_never_copies_ok_reason(self) -> None:
        now = 1_750_000_000.0
        specs = _two_room_specs()
        fp, cal, _bssids, _obs, soak = _build_custom_floorplan_fixture(specs, active_idx=0)
        write_json_atomic(self.tmpdir / "room_calibration.json", cal)
        write_json_atomic(self.tmpdir / "latest_soak.json", soak)
        # Craft a state file that claims reason="OK" while rooms are all STANDBY
        bad_state = {
            "schema_version": 1,
            "sample_ts": now - 1.0,
            "overall_state": "STANDBY",
            "reason": "OK",
            "active_room": None,
            "rooms": [
                {
                    "room_id": "studio",
                    "state": "STANDBY",
                    "reason": "OK",
                    "probability": None,
                    "volume_confidence": None,
                },
                {
                    "room_id": "office",
                    "state": "STANDBY",
                    "reason": "OK",
                    "probability": None,
                    "volume_confidence": None,
                },
            ],
        }
        write_json_atomic(self.tmpdir / "occupancy_state.json", bad_state)
        # Force graduation_ready=True to exercise the final STANDBY fallback branch directly
        fake_gate_report = {
            "graduation_ready": True,
            "gates": [
                {"gate": 1, "name": "offline_model_standby_and_isolation", "status": "PASS", "reason": "ok"},
                {"gate": 2, "name": "on_device_calibration_and_zero_mock", "status": "PASS", "reason": "ok", "calibrated_rooms": 2},
                {"gate": 3, "name": "soak_20m_rss_under_350mb", "status": "PASS", "reason": "ok"},
                {"gate": 4, "name": "production_promotion", "status": "READY", "reason": "ok"},
            ],
        }
        deck_server.invalidate_rfmap_cache()
        with mock.patch.object(rfmap_gates, "evaluate_all_gates", return_value=fake_gate_report):
            snap = deck_server.get_rfmap_snapshot(now=now)
        self.assertEqual(snap["overall_state"], "STANDBY")
        self.assertNotEqual(snap["reason"].upper(), "OK")
        self.assertIsNone(snap["active_room"])
        for room in snap["rooms"]:
            self.assertEqual(room["state"], "STANDBY")
            self.assertNotEqual(room["reason"].upper(), "OK")
            self.assertIsNone(room["probability"])
            self.assertIsNone(room["volume_confidence"])
            self.assertTrue(isinstance(room["p"], list) and len(room["p"]) >= 3)

    def test_invalid_or_oversized_calibration_falls_back_to_default_8_rooms(self) -> None:
        now = 1_750_000_000.0
        # 1. Invalid floorplan inside room_calibration.json
        write_json_atomic(
            self.tmpdir / "room_calibration.json",
            {"schema_version": 1, "floorplan": {"rooms": []}, "quiet_baseline": {}, "rooms": {}},
        )
        deck_server.invalidate_rfmap_cache()
        snap_invalid = deck_server.get_rfmap_snapshot(now=now)
        self.assertEqual(snap_invalid["overall_state"], "STANDBY")
        self.assertNotEqual(snap_invalid["reason"], "OK")
        self.assertEqual(snap_invalid["total_rooms"], 8)
        self.assertEqual([r["room_id"] for r in snap_invalid["rooms"]], list(ROOM_IDS))
        for r in snap_invalid["rooms"]:
            self.assertTrue(isinstance(r["p"], list) and len(r["p"]) >= 3)

        # 2. Oversized room_calibration.json (> RFMAP_MAX_STATE_BYTES)
        oversized = "{" + (" " * (deck_server.RFMAP_MAX_STATE_BYTES + 16)) + "}"
        (self.tmpdir / "room_calibration.json").write_text(oversized, encoding="utf-8")
        deck_server.invalidate_rfmap_cache()
        snap_big = deck_server.get_rfmap_snapshot(now=now)
        self.assertEqual(snap_big["overall_state"], "STANDBY")
        self.assertNotEqual(snap_big["reason"], "OK")
        self.assertEqual(snap_big["total_rooms"], 8)
        self.assertEqual([r["room_id"] for r in snap_big["rooms"]], list(ROOM_IDS))

    def test_custom_floorplan_cache_hit_and_invalidation_on_calibration_change(self) -> None:
        now = 1_750_000_000.0
        specs2 = _two_room_specs()
        fp2, cal2, _b2, obs2, soak2 = _build_custom_floorplan_fixture(specs2, active_idx=0)
        write_json_atomic(self.tmpdir / "room_calibration.json", cal2)
        state2 = RoomOccupancyScorer(floorplan=fp2, calibration=cal2).score(obs2, sample_ts=now - 1.0, now=now)
        write_json_atomic(self.tmpdir / "occupancy_state.json", state2)
        write_json_atomic(self.tmpdir / "latest_soak.json", soak2)
        deck_server.invalidate_rfmap_cache()

        with mock.patch.object(
            rfmap_gates, "evaluate_all_gates", wraps=rfmap_gates.evaluate_all_gates
        ) as eval_spy:
            first = deck_server.get_rfmap_snapshot(now=now)
            second = deck_server.get_rfmap_snapshot(now=now + 1.0)
            self.assertEqual(eval_spy.call_count, 1)
            self.assertEqual(first["total_rooms"], 2)
            self.assertEqual(second["total_rooms"], 2)
            self.assertEqual([r["room_id"] for r in second["rooms"]], ["studio", "office"])
            self.assertEqual(second["rooms"][0]["p"], first["rooms"][0]["p"])

            # Modify room_calibration.json to a 10-room floorplan -> immediate cache invalidation
            specs10 = _ten_room_specs()
            fp10, cal10, _b10, obs10, _soak10 = _build_custom_floorplan_fixture(specs10, active_idx=0)
            write_json_atomic(self.tmpdir / "room_calibration.json", cal10)
            state10 = RoomOccupancyScorer(floorplan=fp10, calibration=cal10).score(obs10, sample_ts=now, now=now + 1.5)
            write_json_atomic(self.tmpdir / "occupancy_state.json", state10)

            third = deck_server.get_rfmap_snapshot(now=now + 1.5)
            self.assertEqual(eval_spy.call_count, 2)
            self.assertEqual(third["total_rooms"], 10)
            self.assertEqual(third["calibrated_rooms"], 10)
            self.assertEqual(third["active_room"], "zone_1")
            self.assertEqual([r["room_id"] for r in third["rooms"]], [s[0] for s in specs10])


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

    def test_kiosk_rfmap_custom_floorplan_overlay_mismatched_and_matched_layouts(self) -> None:
        console_errors = []
        page_errors = []

        # 1. Calibrated 2-room floorplan while browser still holds default 8-room layout
        now = time.time()
        specs2 = _two_room_specs()
        fp2, cal2, _b2, obs2, soak2 = _build_custom_floorplan_fixture(specs2, active_idx=0)
        write_json_atomic(self.tmpdir / "room_calibration.json", cal2)
        state2 = RoomOccupancyScorer(floorplan=fp2, calibration=cal2).score(obs2, sample_ts=now - 1.0, now=now)
        write_json_atomic(self.tmpdir / "occupancy_state.json", state2)
        write_json_atomic(self.tmpdir / "latest_soak.json", soak2)
        deck_server.invalidate_rfmap_cache()

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 800})
            page = context.new_page()
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            page.goto(f"http://127.0.0.1:{self.port}/map/?kiosk=1", wait_until="domcontentloaded")
            page.wait_for_selector("#bRfmap", timeout=10000)
            page.click("#bRfmap")
            page.wait_for_function(
                "() => { var el = document.querySelector('#rfmapPanel'); return el && el.textContent.indexOf('OCCUPIED') !== -1; }",
                timeout=10000,
            )
            panel_txt = page.text_content("#rfmapPanel")
            self.assertIn("OCCUPIED · STUDIO", panel_txt)
            self.assertIn("2/2 ROOMS CALIBRATED", panel_txt)
            self.assertIn("differs from loaded map layout", panel_txt)
            self.assertEqual(page.locator("#gRfmap polygon.rfmap-poly").count(), 2)
            self.assertEqual(page.locator("#gRfmap polygon[data-rf-room='studio'].st-occupied").count(), 1)
            self.assertEqual(page.locator("#gRfmap polygon[data-rf-room='office'].st-quiet").count(), 1)
            self.assertEqual(page.locator("#gRfmap text[data-rf-name='studio']").count(), 1)
            # Non-goal guardrail: never overwrite user's localStorage layout from /api/rfmap
            self.assertIsNone(page.evaluate("() => localStorage.getItem('amap_layout')"))
            context.close()

            # 2. Calibrated 10-room floorplan when browser layout matches custom rooms
            now = time.time()
            specs10 = _ten_room_specs()
            fp10, cal10, _b10, obs10, soak10 = _build_custom_floorplan_fixture(specs10, active_idx=0)
            write_json_atomic(self.tmpdir / "room_calibration.json", cal10)
            state10 = RoomOccupancyScorer(floorplan=fp10, calibration=cal10).score(obs10, sample_ts=now - 1.0, now=now)
            write_json_atomic(self.tmpdir / "occupancy_state.json", state10)
            write_json_atomic(self.tmpdir / "latest_soak.json", soak10)
            deck_server.invalidate_rfmap_cache()

            custom_layout = {
                "meta": {"name": "Custom 10-Room", "grid": 25, "planRev": 20261201},
                "rooms": [
                    {"id": rid, "name": name, "p": poly}
                    for rid, name, poly in specs10
                ],
                "lights": [],
            }
            context2 = browser.new_context(viewport={"width": 1280, "height": 800})
            page2 = context2.new_page()
            page2.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            page2.on("pageerror", lambda err: page_errors.append(str(err)))
            page2.add_init_script(
                "localStorage.setItem('amap_layout', " + json.dumps(json.dumps(custom_layout)) + ");"
            )
            page2.goto(f"http://127.0.0.1:{self.port}/map/?kiosk=1", wait_until="domcontentloaded")
            page2.wait_for_selector("#bRfmap", timeout=10000)
            page2.click("#bRfmap")
            page2.wait_for_function(
                "() => { var el = document.querySelector('#rfmapPanel'); return el && el.textContent.indexOf('OCCUPIED') !== -1; }",
                timeout=10000,
            )
            panel_txt2 = page2.text_content("#rfmapPanel")
            self.assertIn("OCCUPIED · ZONE 1", panel_txt2)
            self.assertIn("10/10 ROOMS CALIBRATED", panel_txt2)
            self.assertNotIn("differs from loaded map layout", panel_txt2)
            self.assertEqual(page2.locator("#gRfmap polygon.rfmap-poly").count(), 10)
            self.assertEqual(page2.locator("#gRfmap polygon[data-rf-room='zone_1'].st-occupied").count(), 1)
            self.assertEqual(page2.locator("#gRfmap polygon.rfmap-poly.st-quiet").count(), 9)
            context2.close()
            browser.close()

        self.assertEqual(console_errors, [], f"Unexpected console errors: {console_errors}")
        self.assertEqual(page_errors, [], f"Unexpected page errors: {page_errors}")


if __name__ == "__main__":
    unittest.main()
