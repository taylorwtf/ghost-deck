#!/usr/bin/env python3
"""Unit tests for wifi_motion_lab per_bssid_metrics and deck/lab/rfmap_fusion.py."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab import rfmap_fusion, runtime, wifi_motion_lab as wml, wifi_phy_probe


def _write_json(path: str, obj: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, sort_keys=True)


def _write_jsonl(path: str, records: list[dict]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")


class TestWifiMotionPerBssidMetrics(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="wml_bssid_test_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_associated_mode_emits_per_bssid_metrics_and_respects_zero_mock(self) -> None:
        cfg = wml.DetectorConfig(warmup_samples=3, window_s=30.0, short_window_s=10.0)
        det = wml.MotionDetector(cfg)

        # Warmup sample with BSSID -> variance/z_score are None
        res_warm = det.update(
            10.0,
            {"rssi_dbm": -55.0, "bssid": "AA:BB:CC:DD:EE:01", "source": "signal_poll"},
        )
        self.assertEqual(res_warm["state"], "STANDBY")
        self.assertEqual(len(res_warm["per_bssid_metrics"]), 1)
        self.assertEqual(res_warm["per_bssid_metrics"][0]["bssid"], "aa:bb:cc:dd:ee:01")
        self.assertEqual(res_warm["per_bssid_metrics"][0]["rssi_dbm"], -55.0)
        self.assertIsNone(res_warm["per_bssid_metrics"][0]["variance"])
        self.assertIsNone(res_warm["per_bssid_metrics"][0]["z_score"])

        # Complete warmup
        det.update(11.0, {"rssi_dbm": -55.0, "bssid": "AA:BB:CC:DD:EE:01", "source": "signal_poll"})
        res_live = det.update(
            12.0,
            {"rssi_dbm": -56.0, "bssid": "AA:BB:CC:DD:EE:01", "source": "signal_poll"},
        )
        self.assertEqual(res_live["state"], "STILL")
        self.assertEqual(len(res_live["per_bssid_metrics"]), 1)
        m = res_live["per_bssid_metrics"][0]
        self.assertEqual(m["bssid"], "aa:bb:cc:dd:ee:01")
        self.assertEqual(m["rssi_dbm"], -56.0)
        self.assertIsNotNone(m["variance"])
        self.assertIsNotNone(m["z_score"])

        # Disconnect -> STANDBY with empty per_bssid_metrics
        res_off = det.update(13.0, None, error_reason="WIFI_DISCONNECTED")
        self.assertEqual(res_off["state"], "STANDBY")
        self.assertEqual(res_off["per_bssid_metrics"], [])

        # /proc/net/wireless fallback with no BSSID -> must not fabricate BSSID
        for i in range(3):
            res_proc = det.update(
                20.0 + i,
                {"rssi_dbm": -55.0, "bssid": None, "source": "proc_wireless"},
            )
        self.assertEqual(res_proc["state"], "STILL")
        self.assertEqual(res_proc["per_bssid_metrics"], [])

    def test_unassociated_mode_emits_bounded_per_bssid_metrics(self) -> None:
        cfg = wml.DetectorConfig(
            ambient_top_k=5,
            ambient_warmup_samples=3,
            max_bssid_metrics=3,
            window_s=30.0,
            short_window_s=10.0,
        )
        det = wml.MotionDetector(cfg)
        bssids = [
            "aa:bb:cc:dd:ee:01",
            "aa:bb:cc:dd:ee:02",
            "aa:bb:cc:dd:ee:03",
            "aa:bb:cc:dd:ee:04",
        ]
        rssis = [
            [-50.0, -58.0, -64.0, -70.0],
            [-50.0, -58.0, -64.0, -70.0],
            [-62.0, -58.0, -64.0, -70.0],
        ]
        res = {}
        for idx, vals in enumerate(rssis):
            reading = {
                "sensing_mode": "unassociated_scan",
                "scan_fresh": True,
                "ambient_bssids": [
                    {"bssid": b, "rssi_dbm": r} for b, r in zip(bssids, vals)
                ],
            }
            res = det.update(100.0 + idx * 5.0, reading)

        self.assertEqual(res["link_status"], "LIVE")
        self.assertTrue(res["warmup_complete"])
        metrics = res["per_bssid_metrics"]
        # Strictly bounded by max_bssid_metrics=3
        self.assertEqual(len(metrics), 3)
        for item in metrics:
            self.assertEqual(set(item.keys()), {"bssid", "rssi_dbm", "variance", "z_score"})
            self.assertIsNotNone(item["variance"])
            self.assertIsNotNone(item["z_score"])

    def test_daemon_step_writes_per_bssid_metrics_alongside_scalar_keys(self) -> None:
        state_path = os.path.join(self.tmpdir, "wifi_motion_state.json")
        events_path = os.path.join(self.tmpdir, "wifi_motion_events.jsonl")

        class _StaticSampler:
            def __init__(self) -> None:
                self.n = 0

            def sample(self):
                self.n += 1
                rssi = -55.0 if self.n < 4 else -64.0
                return (
                    {"rssi_dbm": rssi, "bssid": "aa:bb:cc:dd:ee:01", "source": "signal_poll"},
                    None,
                )

            def close(self) -> None:
                pass

        clock = [1000.0]
        daemon = wml.WifiMotionLabDaemon(
            sampler=_StaticSampler(),  # type: ignore[arg-type]
            detector=wml.MotionDetector(wml.DetectorConfig(warmup_samples=3)),
            state_path=state_path,
            events_writer=runtime.RotatingJsonlWriter(events_path, max_total_bytes=4096),
            monotonic_fn=lambda: clock[0],
            wall_time_fn=lambda: 1_750_000_000.0 + clock[0],
            sleep_fn=lambda _s: None,
        )
        for _ in range(4):
            clock[0] += 0.5
            daemon.step()

        saved = runtime.load_json_opt(state_path)
        self.assertIsNotNone(saved)
        assert saved is not None
        # Existing scalar keys preserved
        for key in ("state", "link_status", "rssi_dbm", "variance", "z_score", "bssid"):
            self.assertIn(key, saved)
        # New per_bssid_metrics present
        self.assertIn("per_bssid_metrics", saved)
        self.assertEqual(len(saved["per_bssid_metrics"]), 1)
        self.assertEqual(saved["per_bssid_metrics"][0]["bssid"], "aa:bb:cc:dd:ee:01")
        self.assertGreater(saved["per_bssid_metrics"][0]["variance"], 0.0)


class TestRfmapMultiRadioFusion(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="rfmap_fusion_test_")
        self.now = 1_750_000_100.0
        self.wifi_state = os.path.join(self.tmpdir, "wifi_motion_state.json")
        self.wifi_phy_db = os.path.join(self.tmpdir, "wifi_phy.db")
        self.lte_state = os.path.join(self.tmpdir, "lte_phy_tap_state.json")
        self.lte_dir = os.path.join(self.tmpdir, "phy_tap")
        self.ble_path = os.path.join(self.tmpdir, "ble_telemetry.jsonl")
        self.out_state = os.path.join(self.tmpdir, "rfmap_fusion_state.json")
        self.out_events = os.path.join(self.tmpdir, "rfmap_fusion_events.jsonl")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _make_daemon(self, ble_path: str | None = None) -> rfmap_fusion.RfmapFusionDaemon:
        return rfmap_fusion.RfmapFusionDaemon(
            state_path=self.out_state,
            events_writer=runtime.RotatingJsonlWriter(
                self.out_events, max_total_bytes=4096, backup_count=1
            ),
            wifi_motion_state_path=self.wifi_state,
            wifi_phy_db_path=self.wifi_phy_db,
            lte_state_path=self.lte_state,
            lte_jsonl_dir=self.lte_dir,
            ble_telemetry_path=ble_path,
            monotonic_fn=lambda: 10.0,
            wall_time_fn=lambda: self.now,
            sleep_fn=lambda _s: None,
        )

    def _seed_wifi_motion(self, *, perturbed: bool, multi_bssid: bool = True) -> None:
        if multi_bssid:
            metrics = (
                [
                    {"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -62.0, "variance": 5.2, "z_score": -4.1},
                    {"bssid": "aa:bb:cc:dd:ee:02", "rssi_dbm": -68.0, "variance": 3.8, "z_score": 3.4},
                ]
                if perturbed
                else [
                    {"bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -55.0, "variance": 0.12, "z_score": 0.2},
                    {"bssid": "aa:bb:cc:dd:ee:02", "rssi_dbm": -64.0, "variance": 0.15, "z_score": -0.3},
                ]
            )
        else:
            metrics = [
                {
                    "bssid": "aa:bb:cc:dd:ee:01",
                    "rssi_dbm": -63.0 if perturbed else -55.0,
                    "variance": 5.4 if perturbed else 0.1,
                    "z_score": -4.2 if perturbed else 0.15,
                }
            ]
        _write_json(
            self.wifi_state,
            {
                "ts_epoch": self.now - 1.0,
                "state": "MOTION" if perturbed else "STILL",
                "link_status": "LIVE",
                "reason": "VARIANCE_EXCEEDED" if perturbed else "OK",
                "sensing_mode": "unassociated_scan" if multi_bssid else "associated",
                "bssid": None if multi_bssid else "aa:bb:cc:dd:ee:01",
                "rssi_dbm": metrics[0]["rssi_dbm"],
                "variance": metrics[0]["variance"],
                "z_score": metrics[0]["z_score"],
                "per_bssid_metrics": metrics,
            },
        )

    def _seed_lte_tap(self, *, status: str = "LIVE", perturbed: bool = False) -> None:
        _write_json(
            self.lte_state,
            {
                "status": status,
                "reason": "streaming" if status == "LIVE" else "tap_silent_timeout",
                "ts": self.now - 0.5,
                "last_frame_ts": self.now - 0.5,
                "sim": "ABSENT",
            },
        )
        if perturbed:
            rssis = [-85, -85, -86, -85, -91, -80, -93, -82]
        else:
            rssis = [-85, -85, -86, -85, -85, -85, -86, -85]
        records = [
            {
                "type": "phy_0xb112",
                "log_code": "0xB112",
                "rx_ts": self.now - 8.0 + i,
                "rssi_ant0_dbm": val,
                "rssi_ant1_uncertified_dbm": val - 2,
                "sim": "ABSENT",
            }
            for i, val in enumerate(rssis)
        ]
        _write_jsonl(os.path.join(self.lte_dir, "phy_tap_20261220_0001.jsonl"), records)

    def _seed_wifi_phy_db(self, *, perturbed: bool = False) -> None:
        conn = wifi_phy_probe.init_lab_db(self.wifi_phy_db)
        vals = [-55, -55, -56, -63, -52, -64] if perturbed else [-55, -55, -56, -55, -55, -55]
        for idx, rssi in enumerate(vals):
            conn.execute(
                "INSERT INTO bss_phy VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    self.now - 6.0 + idx,
                    "aa:bb:cc:dd:ee:01",
                    "LabNet",
                    5180,
                    rssi,
                    -92,
                    rssi + 92,
                    10,
                    123456 + idx,
                    "80MHz",
                    "00",
                    1,
                    0,
                    "[]",
                ),
            )
        conn.commit()
        conn.close()

    def test_cross_radio_corroboration_boosts_confidence_over_single_radio(self) -> None:
        # 1. Wi-Fi only (LTE & BLE offline) -> single-radio fallback
        self._seed_wifi_motion(perturbed=True, multi_bssid=True)
        wifi_only_doc = self._make_daemon().step()

        self.assertEqual(wifi_only_doc["state"], "OCCUPIED")
        self.assertEqual(wifi_only_doc["consensus_mode"], "single_radio_fallback")
        self.assertEqual(wifi_only_doc["live_radios"], ["wifi"])
        self.assertEqual(wifi_only_doc["standby_radios"], ["lte", "ble"])
        self.assertEqual(wifi_only_doc["sources"]["lte"]["status"], "STANDBY")
        self.assertIsNone(wifi_only_doc["sources"]["lte"]["perturbation_score"])
        self.assertEqual(wifi_only_doc["sources"]["ble"]["status"], "STANDBY")
        self.assertIsNone(wifi_only_doc["sources"]["ble"]["perturbation_score"])

        # 2. Wi-Fi + LTE both perturbed in same 10s window -> corroborated boost
        self._seed_lte_tap(status="LIVE", perturbed=True)
        corroborated_doc = self._make_daemon().step()

        self.assertEqual(corroborated_doc["state"], "OCCUPIED")
        self.assertEqual(corroborated_doc["consensus_mode"], "multi_radio_corroborated")
        self.assertEqual(corroborated_doc["live_radios"], ["wifi", "lte"])
        self.assertEqual(corroborated_doc["perturbed_radios"], ["wifi", "lte"])
        self.assertGreater(
            corroborated_doc["occupancy_confidence"],
            wifi_only_doc["occupancy_confidence"],
        )
        self.assertLessEqual(corroborated_doc["occupancy_confidence"], 1.0)
        link_ids = {l["link_id"] for l in corroborated_doc["active_perturbed_links"]}
        self.assertIn("aa:bb:cc:dd:ee:01", link_ids)
        self.assertIn("lte:0xb112:ant0", link_ids)

    def test_single_radio_spike_does_not_override_quiet_secondary_radio(self) -> None:
        # Wi-Fi AP power-control jump while LTE 0xB112 is live and quiet
        self._seed_wifi_motion(perturbed=True, multi_bssid=False)
        self._seed_lte_tap(status="LIVE", perturbed=False)
        doc = self._make_daemon().step()

        self.assertEqual(doc["state"], "STILL")
        self.assertEqual(doc["consensus_mode"], "single_radio_uncorroborated")
        self.assertEqual(doc["reason"], "SINGLE_RADIO_UNCORROBORATED:WIFI")
        self.assertLess(doc["occupancy_confidence"], doc["thresholds"]["occupancy_threshold"])
        self.assertEqual(doc["live_radios"], ["wifi", "lte"])
        self.assertEqual(doc["perturbed_radios"], ["wifi"])
        # Perturbed link is still surfaced for diagnostics
        self.assertEqual(len(doc["active_perturbed_links"]), 1)
        self.assertEqual(doc["active_perturbed_links"][0]["link_id"], "aa:bb:cc:dd:ee:01")

        # Symmetric case: LTE spikes while Wi-Fi is live and quiet
        self._seed_wifi_motion(perturbed=False, multi_bssid=True)
        self._seed_lte_tap(status="LIVE", perturbed=True)
        doc2 = self._make_daemon().step()

        self.assertEqual(doc2["state"], "STILL")
        self.assertEqual(doc2["consensus_mode"], "single_radio_uncorroborated")
        self.assertEqual(doc2["reason"], "SINGLE_RADIO_UNCORROBORATED:LTE")
        self.assertLess(doc2["occupancy_confidence"], doc2["thresholds"]["occupancy_threshold"])

    def test_single_radio_outage_degrades_cleanly_to_standby(self) -> None:
        # LTE tap explicitly reports STANDBY (e.g. tap_silent_timeout) while Wi-Fi is live & quiet
        self._seed_wifi_motion(perturbed=False, multi_bssid=True)
        self._seed_lte_tap(status="STANDBY", perturbed=True)
        doc = self._make_daemon().step()

        self.assertEqual(doc["sources"]["lte"]["status"], "STANDBY")
        self.assertEqual(doc["sources"]["lte"]["reason"], "tap_silent_timeout")
        self.assertIsNone(doc["sources"]["lte"]["perturbation_score"])
        self.assertEqual(doc["live_radios"], ["wifi"])
        self.assertEqual(doc["standby_radios"], ["lte", "ble"])
        self.assertEqual(doc["consensus_mode"], "single_radio_fallback")
        self.assertEqual(doc["state"], "STILL")

        # All radios offline -> STANDBY
        os.remove(self.wifi_state)
        doc_all_off = self._make_daemon().step()
        self.assertEqual(doc_all_off["state"], "STANDBY")
        self.assertEqual(doc_all_off["reason"], "NO_LIVE_RADIOS")
        self.assertEqual(doc_all_off["occupancy_confidence"], 0.0)
        self.assertEqual(doc_all_off["live_radios"], [])
        self.assertEqual(doc_all_off["standby_radios"], ["wifi", "lte", "ble"])

    def test_wifi_phy_db_read_only_enrichment_and_no_creation(self) -> None:
        # When wifi_phy.db is absent, fusion must NOT create it
        self.assertFalse(os.path.exists(self.wifi_phy_db))
        self._seed_wifi_motion(perturbed=True, multi_bssid=False)
        self._make_daemon().step()
        self.assertFalse(os.path.exists(self.wifi_phy_db))

        # When wifi_phy.db exists, fusion reads it read-only and enriches metadata
        self._seed_wifi_phy_db(perturbed=True)
        stat_before = os.stat(self.wifi_phy_db)
        doc = self._make_daemon().step()
        stat_after = os.stat(self.wifi_phy_db)

        self.assertEqual(stat_before.st_mtime_ns, stat_after.st_mtime_ns)
        self.assertEqual(stat_before.st_size, stat_after.st_size)
        self.assertEqual(doc["sources"]["wifi"]["phy_db_status"], "LIVE")
        link = doc["sources"]["wifi"]["links"][0]
        self.assertEqual(link["metadata"]["freq_mhz"], 5180)
        self.assertEqual(link["metadata"]["width"], "80MHz")
        self.assertTrue(link["metadata"]["ftm_responder"])

    def test_optional_ble_telemetry_corroboration_and_standby(self) -> None:
        self._seed_wifi_motion(perturbed=True, multi_bssid=False)
        ble_records = [
            {"ts": self.now - 6.0 + i, "addr": "11:22:33:44:55:66", "rssi_dbm": val}
            for i, val in enumerate([-62, -62, -63, -72, -59, -74])
        ]
        _write_jsonl(self.ble_path, ble_records)

        doc = self._make_daemon(ble_path=self.ble_path).step()
        self.assertEqual(doc["sources"]["ble"]["status"], "LIVE")
        self.assertTrue(doc["sources"]["ble"]["perturbed"])
        self.assertEqual(doc["consensus_mode"], "multi_radio_corroborated")
        self.assertEqual(doc["state"], "OCCUPIED")
        self.assertEqual(doc["live_radios"], ["wifi", "ble"])
        self.assertEqual(doc["standby_radios"], ["lte"])
        link_ids = {l["link_id"] for l in doc["active_perturbed_links"]}
        self.assertIn("ble:11:22:33:44:55:66", link_ids)

    def test_cli_once_summary_and_lock_contention(self) -> None:
        self._seed_wifi_motion(perturbed=True, multi_bssid=True)
        self._seed_lte_tap(status="LIVE", perturbed=True)
        lockfile = os.path.join(self.tmpdir, "rfmap_fusion.lock")

        # 1. --once --json writes atomic state and outputs JSON
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = rfmap_fusion.main(
                [
                    "--once",
                    "--json",
                    "--state-file",
                    self.out_state,
                    "--events-file",
                    self.out_events,
                    "--lockfile",
                    lockfile,
                    "--wifi-motion-state",
                    self.wifi_state,
                    "--wifi-phy-db",
                    self.wifi_phy_db,
                    "--lte-state-file",
                    self.lte_state,
                    "--lte-jsonl-dir",
                    self.lte_dir,
                ]
            )
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.isfile(self.out_state))
        parsed = json.loads(buf.getvalue())
        self.assertIn("occupancy_confidence", parsed)
        self.assertGreaterEqual(parsed["occupancy_confidence"], 0.0)
        self.assertLessEqual(parsed["occupancy_confidence"], 1.0)

        # 2. --summary --json reads persisted state cleanly
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc2 = rfmap_fusion.main(["--summary", "--json", "--state-file", self.out_state])
        self.assertEqual(rc2, 0)
        summary = json.loads(buf2.getvalue())
        self.assertEqual(summary["state"], parsed["state"])

        # 3. Lock contention exits cleanly with STANDBY_LOCK_CONTENDED
        holder = runtime.LabInstanceLock(lockfile)
        holder.acquire()
        try:
            buf3 = io.StringIO()
            with contextlib.redirect_stdout(buf3):
                rc3 = rfmap_fusion.main(
                    [
                        "--once",
                        "--state-file",
                        self.out_state,
                        "--events-file",
                        self.out_events,
                        "--lockfile",
                        lockfile,
                    ]
                )
            self.assertEqual(rc3, 0)
            self.assertIn(runtime.STANDBY_LOCK_CONTENDED, buf3.getvalue())
        finally:
            holder.release()


if __name__ == "__main__":
    unittest.main()
