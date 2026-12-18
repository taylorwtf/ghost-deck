import io
import json
import os
import sqlite3
import struct
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from unittest import mock

DECK_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "deck"))
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server
import lte_decode
import rf_watchdog


def _make_rrc_ota_dlf_record(qc_raw_ts, pci, earfcn, msg_bytes, chtype=0x2D):
    """Build a single 0xB0C0 DLF record compatible with lte_decode.parse_ext."""
    # ev=1 (<8 => 2-byte freq 'H', <25 => 6-byte prefix)
    prefix = struct.pack("<BBBBH", 1, 10, 0, 0, pci)
    hdr = struct.pack("<HHBH", earfcn, 100, chtype, len(msg_bytes))
    body = prefix + hdr + msg_bytes
    total_len = 12 + len(body)
    dlf_hdr = struct.pack("<HHQ", total_len, lte_decode.LOG_RRC_OTA, qc_raw_ts)
    return dlf_hdr + body


def _init_rf_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi("
        "bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, "
        "cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS events(ts REAL, src TEXT, kind TEXT, data TEXT)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS watch(key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS cells(ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS gnss(ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist(key TEXT, ts REAL, v INT)")
    conn.commit()
    conn.close()


class TestPerPciMibDecoder(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.ring = os.path.join(self.root, "ring")
        os.makedirs(self.ring, exist_ok=True)
        self.db_path = os.path.join(self.root, "rf.db")
        _init_rf_db(self.db_path)
        self.lte_state = os.path.join(self.root, "lte_state.json")
        self.decode_state = os.path.join(self.root, "decode_state.json")
        self.cells_f = os.path.join(self.root, "decoded_cells.json")
        self.mib_f = os.path.join(self.root, "mib_obs.json")
        self.page_f = os.path.join(self.root, "paging_obs.json")
        self.phy_f = os.path.join(self.root, "phy_rssi.json")

        self.mib_208 = {
            "message": {
                "dl-Bandwidth": "n25",
                "phich-Config": {"phich-Resource": "oneSixth"},
                "schedulingInfoSIB1-BR-r13": 0,
                "systemInfoUnchanged-BR-r15": False,
                "partEARFCN-r17": ("spare", 0),
            }
        }
        self.mib_367 = {
            "message": {
                "dl-Bandwidth": "n50",
                "phich-Config": {"phich-Resource": "half"},
                "schedulingInfoSIB1-BR-r13": 1,
                "systemInfoUnchanged-BR-r15": False,
                "partEARFCN-r17": ("spare", 1),
            }
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _patch_lte_decode(self, adec_side_effect):
        return mock.patch.multiple(
            lte_decode,
            RING=self.ring,
            RFDB=self.db_path,
            LTE_STATE=self.lte_state,
            STATE_F=self.decode_state,
            CELLS_F=self.cells_f,
            MIB_F=self.mib_f,
            PAGE_F=self.page_f,
            PHY_F=self.phy_f,
            _adec=mock.MagicMock(side_effect=adec_side_effect),
        )

    def test_decode_once_emits_per_cell_mib_obs_and_preserves_per_cell_decoded_cells(self):
        rec_208 = _make_rrc_ota_dlf_record(1000 << 20, 208, 2000, b"MIB208")
        rec_367 = _make_rrc_ota_dlf_record(2000 << 20, 367, 2000, b"MIB367")
        with open(os.path.join(self.ring, "001.dlf"), "wb") as fh:
            fh.write(rec_208 + rec_367)

        def fake_adec(cls_name, msg, maxoff=3):
            if cls_name == "BCCH_BCH_Message":
                if msg == b"MIB208":
                    return self.mib_208
                if msg == b"MIB367":
                    return self.mib_367
            return None

        with self._patch_lte_decode(fake_adec):
            lte_decode.decode_once()

        with open(self.mib_f) as fh:
            mob = json.load(fh)

        # Backward-compatible fields preserved
        self.assertIn("ts", mob)
        self.assertEqual(mob["last"], lte_decode.mib_facts(self.mib_367))
        self.assertEqual(
            mob["fps"],
            [lte_decode.mib_facts(self.mib_208), lte_decode.mib_facts(self.mib_367)],
        )

        # Per-cell map populated with both PCIs
        self.assertIn("by_cell", mob)
        self.assertEqual(set(mob["by_cell"].keys()), {"208:2000", "367:2000"})
        self.assertEqual(mob["by_cell"]["208:2000"]["pci"], 208)
        self.assertEqual(mob["by_cell"]["208:2000"]["earfcn"], 2000)
        self.assertEqual(
            mob["by_cell"]["208:2000"]["fp"], lte_decode.mib_facts(self.mib_208)
        )
        self.assertEqual(mob["by_cell"]["367:2000"]["pci"], 367)
        self.assertEqual(mob["by_cell"]["367:2000"]["earfcn"], 2000)
        self.assertEqual(
            mob["by_cell"]["367:2000"]["fp"], lte_decode.mib_facts(self.mib_367)
        )
        self.assertLess(
            mob["by_cell"]["208:2000"]["ts"], mob["by_cell"]["367:2000"]["ts"]
        )

        # decoded_cells.json keeps each cell's own MIB without overwriting the other
        with open(self.cells_f) as fh:
            decoded_cells = json.load(fh)
        by_key = {(c["pci"], c["earfcn"]): c for c in decoded_cells}
        self.assertEqual(
            by_key[(208, 2000)]["mib"], lte_decode.mib_facts(self.mib_208)
        )
        self.assertEqual(
            by_key[(367, 2000)]["mib"], lte_decode.mib_facts(self.mib_367)
        )
        self.assertNotEqual(
            by_key[(208, 2000)]["mib_t"], by_key[(367, 2000)]["mib_t"]
        )

        # rf.db mib table schema unchanged and populated
        conn = sqlite3.connect(self.db_path)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(mib)")]
        self.assertEqual(cols, ["ts", "json"])
        rows = conn.execute("SELECT ts, json FROM mib ORDER BY ts").fetchall()
        conn.close()
        self.assertEqual(len(rows), 2)
        self.assertEqual(json.loads(rows[0][1]), lte_decode.mib_facts(self.mib_208))
        self.assertEqual(json.loads(rows[1][1]), lte_decode.mib_facts(self.mib_367))

        # Second pass with only PCI 367 must not clobber PCI 208's MIB
        rec_367_2 = _make_rrc_ota_dlf_record(3000 << 20, 367, 2000, b"MIB367")
        with open(os.path.join(self.ring, "002.dlf"), "wb") as fh:
            fh.write(rec_367_2)

        with self._patch_lte_decode(fake_adec):
            lte_decode.decode_once()

        with open(self.cells_f) as fh:
            decoded_cells_2 = json.load(fh)
        by_key_2 = {(c["pci"], c["earfcn"]): c for c in decoded_cells_2}
        self.assertEqual(
            by_key_2[(208, 2000)]["mib"], lte_decode.mib_facts(self.mib_208)
        )
        self.assertEqual(
            by_key_2[(367, 2000)]["mib"], lte_decode.mib_facts(self.mib_367)
        )


class TestWatchdogPerPciMibAndSharedSqlite(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.db_path = os.path.join(self.root, "rf.db")
        _init_rf_db(self.db_path)
        self.state_f = os.path.join(self.root, "deck_state.json")
        self.base_f = os.path.join(self.root, "watchdog.json")
        self.out_f = os.path.join(self.root, "watchdog_state.json")
        self.wd_reset_f = os.path.join(self.root, "wd_reset")
        self.lte_state_f = os.path.join(self.root, "lte_state.json")
        self.mib_obs_f = os.path.join(self.root, "mib_obs.json")
        self.paging_obs_f = os.path.join(self.root, "paging_obs.json")

        with open(self.state_f, "w") as fh:
            json.dump({"lte": "DIAG_LIVE_VIA_USB"}, fh)
        with open(self.lte_state_f, "w") as fh:
            json.dump({"cells": []}, fh)

        self.fp_208 = {
            "dl_bw": "n25",
            "phich": "oneSixth",
            "sched_br": 0,
            "siunchanged": False,
            "part_earfcn": "0",
        }
        self.fp_367 = {
            "dl_bw": "n50",
            "phich": "half",
            "sched_br": 1,
            "siunchanged": False,
            "part_earfcn": "1",
        }
        self.fp_208_spoof = {
            "dl_bw": "n100",
            "phich": "two",
            "sched_br": 2,
            "siunchanged": True,
            "part_earfcn": "3",
        }
        rf_watchdog.ALERT_T.clear()

    def tearDown(self):
        self.tmp.cleanup()
        rf_watchdog.ALERT_T.clear()

    def _patch_watchdog(self):
        return mock.patch.multiple(
            rf_watchdog,
            DB=self.db_path,
            STATE=self.state_f,
            BASE=self.base_f,
            OUT=self.out_f,
            WD_RESET=self.wd_reset_f,
            LTE_STATE=self.lte_state_f,
            MIB_OBS=self.mib_obs_f,
            PAGING_OBS=self.paging_obs_f,
            ha_push=mock.MagicMock(),
        )

    def _write_mib_obs(self, cells_map, last_fp=None):
        if last_fp is None:
            last_fp = next(iter(cells_map.values()))["fp"]
        payload = {
            "ts": time.time(),
            "last": last_fp,
            "fps": [v["fp"] for v in cells_map.values()],
            "by_cell": cells_map,
        }
        with open(self.mib_obs_f, "w") as fh:
            json.dump(payload, fh)

    def test_alternating_legitimate_pcis_zero_false_cell_reconfig(self):
        base = {"bssids": {}, "ssid_bss": {}, "mib_by_cell": {}}
        alerts = []
        seq = [
            {"208:2000": {"pci": 208, "earfcn": 2000, "fp": self.fp_208, "ts": 1.0}},
            {"367:2000": {"pci": 367, "earfcn": 2000, "fp": self.fp_367, "ts": 2.0}},
            {"208:2000": {"pci": 208, "earfcn": 2000, "fp": self.fp_208, "ts": 3.0}},
            {"367:2000": {"pci": 367, "earfcn": 2000, "fp": self.fp_367, "ts": 4.0}},
        ]

        with self._patch_watchdog():
            for obs in seq:
                self._write_mib_obs(obs)
                base, alerts = rf_watchdog.run_cycle(base, alerts)

        baselines = [a for a in alerts if a["rule"] == "MIB_BASELINE"]
        reconfigs = [a for a in alerts if a["rule"] == "CELL_RECONFIG"]
        self.assertEqual(len(baselines), 2)
        self.assertEqual(len(reconfigs), 0)
        self.assertEqual(
            {a["key"] for a in baselines}, {"MIB:208:2000", "MIB:367:2000"}
        )
        self.assertEqual(base["mib_by_cell"]["208:2000"], self.fp_208)
        self.assertEqual(base["mib_by_cell"]["367:2000"], self.fp_367)

    def test_true_mib_change_on_same_pci_earfcn_triggers_high_alert(self):
        base = {
            "bssids": {},
            "ssid_bss": {},
            "mib_by_cell": {"208:2000": self.fp_208, "367:2000": self.fp_367},
        }
        alerts = []
        self._write_mib_obs(
            {
                "208:2000": {
                    "pci": 208,
                    "earfcn": 2000,
                    "fp": self.fp_208_spoof,
                    "ts": 5.0,
                },
                "367:2000": {
                    "pci": 367,
                    "earfcn": 2000,
                    "fp": self.fp_367,
                    "ts": 5.1,
                },
            }
        )

        with self._patch_watchdog():
            base, alerts = rf_watchdog.run_cycle(base, alerts)

        reconfigs = [a for a in alerts if a["rule"] == "CELL_RECONFIG"]
        self.assertEqual(len(reconfigs), 1)
        self.assertEqual(reconfigs[0]["sev"], "HIGH")
        self.assertEqual(reconfigs[0]["key"], "MIB:208:2000")
        self.assertIn("PCI 208", reconfigs[0]["data"])
        self.assertIn("EARFCN 2000", reconfigs[0]["data"])
        self.assertEqual(base["mib_by_cell"]["208:2000"], self.fp_208_spoof)
        self.assertEqual(base["mib_by_cell"]["367:2000"], self.fp_367)

    def test_same_cycle_uncommitted_writes_and_cell_reconfig_no_lock_and_persists(self):
        # Populate wifi with an OPEN network (triggers NEW_BSSID + CIPHER_OPEN)
        now_ts = time.time()
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
            ("aa:bb:cc:dd:ee:ff", "CafeFree", 6, 2437, -60, "OPEN", "Test", now_ts, now_ts),
        )
        conn.commit()
        conn.close()

        # Populate lte_state with a new cell (triggers NEW_CELL)
        with open(self.lte_state_f, "w") as fh:
            json.dump(
                {"cells": [{"pci": 208, "tac": 1234, "earfcn": 2000, "t": now_ts}]}, fh
            )

        base = {
            "bssids": {},
            "ssid_bss": {},
            "mib_by_cell": {"208:2000": self.fp_208},
        }
        alerts = []
        self._write_mib_obs(
            {
                "208:2000": {
                    "pci": 208,
                    "earfcn": 2000,
                    "fp": self.fp_208_spoof,
                    "ts": now_ts,
                }
            }
        )

        err_buf = io.StringIO()
        t0 = time.monotonic()
        with self._patch_watchdog(), redirect_stderr(err_buf):
            base, alerts = rf_watchdog.run_cycle(base, alerts)
        elapsed = time.monotonic() - t0

        # Must complete immediately without any SQLite lock wait or error
        self.assertLess(elapsed, 1.0)
        self.assertEqual(err_buf.getvalue(), "")

        # Verify all events persisted in rf.db
        conn = sqlite3.connect(self.db_path)
        rows = conn.execute("SELECT src, kind, data FROM events").fetchall()
        conn.close()
        kinds = [r[1] for r in rows]
        self.assertIn("NEW_BSSID", kinds)
        self.assertIn("CIPHER_OPEN", kinds)
        self.assertIn("NEW_CELL", kinds)
        self.assertIn("CELL_RECONFIG", kinds)

        reconfig_data = [r[2] for r in rows if r[1] == "CELL_RECONFIG"][0]
        parsed = json.loads(reconfig_data)
        self.assertEqual(parsed["pci"], 208)
        self.assertEqual(parsed["earfcn"], 2000)
        self.assertEqual(parsed["dl_bw"], "n100")

        # Baseline updated in memory and on disk
        self.assertEqual(base["mib_by_cell"]["208:2000"], self.fp_208_spoof)
        with open(self.base_f) as fh:
            saved_base = json.load(fh)
        self.assertEqual(saved_base["mib_by_cell"]["208:2000"], self.fp_208_spoof)

        # Verify deck_server.field_bundle() maps CELL_RECONFIG event to 2620.0 MHz
        with mock.patch.object(deck_server, "RFDB", self.db_path):
            fb = deck_server.field_bundle()
        reconfig_evts = [e for e in fb["evts"] if e["rule"] == "CELL_RECONFIG"]
        self.assertEqual(len(reconfig_evts), 1)
        self.assertAlmostEqual(reconfig_evts[0]["mhz"], 2620.0)

    def test_legacy_watchdog_json_migration_no_false_alerts_and_readonly_legacy_mib(self):
        legacy_base = {"bssids": {}, "ssid_bss": {}, "mib": dict(self.fp_208)}
        alerts = []

        # Step 1: One-cycle restart gap where mib_obs.json only has legacy "last" (no by_cell)
        with open(self.mib_obs_f, "w") as fh:
            json.dump({"ts": time.time(), "last": self.fp_367, "fps": [self.fp_367]}, fh)

        with self._patch_watchdog():
            base, alerts = rf_watchdog.run_cycle(legacy_base, alerts)

        self.assertEqual([a for a in alerts if a["rule"] == "CELL_RECONFIG"], [])
        self.assertEqual(base["mib"], self.fp_208)  # legacy key untouched (read-only)

        # Step 2: mib_obs.json now includes per-cell by_cell
        self._write_mib_obs(
            {
                "208:2000": {"pci": 208, "earfcn": 2000, "fp": self.fp_208, "ts": 10.0},
                "367:2000": {"pci": 367, "earfcn": 2000, "fp": self.fp_367, "ts": 10.1},
            }
        )
        with self._patch_watchdog():
            base, alerts = rf_watchdog.run_cycle(base, alerts)

        self.assertEqual([a for a in alerts if a["rule"] == "CELL_RECONFIG"], [])
        self.assertEqual(base["mib"], self.fp_208)  # still untouched (read-only)
        self.assertEqual(base["mib_by_cell"]["208:2000"], self.fp_208)
        self.assertEqual(base["mib_by_cell"]["367:2000"], self.fp_367)

        # Step 3: True change on migrated cell triggers CELL_RECONFIG
        self._write_mib_obs(
            {
                "208:2000": {
                    "pci": 208,
                    "earfcn": 2000,
                    "fp": self.fp_208_spoof,
                    "ts": 11.0,
                }
            }
        )
        with self._patch_watchdog():
            base, alerts = rf_watchdog.run_cycle(base, alerts)

        reconfigs = [a for a in alerts if a["rule"] == "CELL_RECONFIG"]
        self.assertEqual(len(reconfigs), 1)
        self.assertEqual(reconfigs[0]["key"], "MIB:208:2000")

    def test_wd_reset_clears_mib_by_cell(self):
        base = {
            "bssids": {"aa:bb:cc:dd:ee:ff": {"ssid": "X", "first": 1}},
            "ssid_bss": {},
            "mib": dict(self.fp_208),
            "mib_by_cell": {"208:2000": self.fp_208},
        }
        with open(self.wd_reset_f, "w") as fh:
            fh.write("1")

        with self._patch_watchdog():
            base, alerts = rf_watchdog.run_cycle(base, [])

        self.assertEqual(base["mib_by_cell"], {})
        self.assertNotIn("mib", base)
        self.assertFalse(os.path.exists(self.wd_reset_f))
        self.assertEqual(alerts[0]["rule"], "BASELINE")

    def test_corrupt_mib_obs_logs_error_to_stderr(self):
        with open(self.mib_obs_f, "w") as fh:
            fh.write("{not valid json")

        err_buf = io.StringIO()
        with self._patch_watchdog(), redirect_stderr(err_buf):
            rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}, "mib_by_cell": {}}, [])

        self.assertIn("mib_watchdog_err:", err_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
