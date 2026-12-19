import json
import os
import sqlite3
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from deck import rf_watchdog


class TestRfWatchdogPerCellMib(unittest.TestCase):
    def setUp(self):
        rf_watchdog.ALERT_T.clear()
        self.fp_a = {
            "dl_bw": "n25",
            "phich": "oneSixth",
            "sched_br": 0,
            "siunchanged": False,
            "part_earfcn": "('spare', (0, 2))",
        }
        self.fp_b = {
            "dl_bw": "n50",
            "phich": "half",
            "sched_br": 0,
            "siunchanged": False,
            "part_earfcn": "('spare', (0, 2))",
        }

    def test_two_cell_replay_records_distinct_baselines_without_reconfig(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "rf.db")
            base = {"bssids": {}, "ssid_bss": {}, "mib": {}}
            alerts = []
            mob = {
                "ts": 1000.0,
                "last": self.fp_b,
                "fps": [self.fp_a, self.fp_b],
                "cells": {
                    "208:2000": dict(self.fp_a),
                    "367:1850": dict(self.fp_b),
                },
            }

            # First observation establishes baselines for both cells
            rf_watchdog.check_mib_obs(mob, base, alerts, 1000.0, db_path=db_path)
            self.assertEqual(set(base["mib"].keys()), {"208:2000", "367:1850"})
            self.assertEqual(base["mib"]["208:2000"], self.fp_a)
            self.assertEqual(base["mib"]["367:1850"], self.fp_b)
            self.assertEqual(len(alerts), 2)
            self.assertTrue(all(a["rule"] == "MIB_BASELINE" for a in alerts))
            self.assertTrue(all(a["sev"] == "INFO" for a in alerts))
            self.assertEqual({a["key"] for a in alerts}, {"MIB:208:2000", "MIB:367:1850"})
            self.assertIn("PCI 208 EARFCN 2000", alerts[0]["data"])
            self.assertIn("PCI 367 EARFCN 1850", alerts[1]["data"])

            # Repeated observation with different "last" order produces zero CELL_RECONFIG
            mob2 = {
                "ts": 1010.0,
                "last": self.fp_a,
                "fps": [self.fp_b, self.fp_a],
                "cells": {
                    "208:2000": dict(self.fp_a),
                    "367:1850": dict(self.fp_b),
                },
            }
            rf_watchdog.check_mib_obs(mob2, base, alerts, 1010.0, db_path=db_path)
            reconfigs = [a for a in alerts if a["rule"] == "CELL_RECONFIG"]
            self.assertEqual(reconfigs, [])

    def test_single_cell_reconfig_alerts_only_changed_cell(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "rf.db")
            base = {
                "bssids": {},
                "ssid_bss": {},
                "mib": {
                    "208:2000": dict(self.fp_a),
                    "367:1850": dict(self.fp_b),
                },
            }
            alerts = []
            changed_a = dict(self.fp_a, dl_bw="n100", phich="two")
            mob = {
                "ts": 2000.0,
                "last": changed_a,
                "fps": [changed_a],
                "cells": {
                    "208:2000": changed_a,
                    "367:1850": dict(self.fp_b),
                },
            }

            rf_watchdog.check_mib_obs(mob, base, alerts, 2000.0, db_path=db_path)
            reconfigs = [a for a in alerts if a["rule"] == "CELL_RECONFIG"]
            self.assertEqual(len(reconfigs), 1)
            alert = reconfigs[0]
            self.assertEqual(alert["sev"], "HIGH")
            self.assertEqual(alert["key"], "MIB:208:2000")
            self.assertEqual(alert["pci"], "208")
            self.assertEqual(alert["earfcn"], "2000")
            self.assertIn("PCI 208 EARFCN 2000", alert["data"])
            self.assertIn("n25->n100", alert["data"])
            self.assertIn("oneSixth->two", alert["data"])

            # Updated only 208:2000; 367:1850 untouched
            self.assertEqual(base["mib"]["208:2000"], changed_a)
            self.assertEqual(base["mib"]["367:1850"], self.fp_b)

            # Event recorded in SQLite
            con = sqlite3.connect(db_path)
            rows = con.execute("SELECT src, rule, data FROM events").fetchall()
            con.close()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0], "watchdog")
            self.assertEqual(rows[0][1], "CELL_RECONFIG")
            ev_data = json.loads(rows[0][2])
            self.assertEqual(ev_data["cell"], "208:2000")
            self.assertEqual(ev_data["pci"], "208")
            self.assertEqual(ev_data["earfcn"], "2000")

    def test_legacy_flat_mib_baseline_migrates_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "rf.db")
            legacy_base = {
                "bssids": {},
                "ssid_bss": {},
                "mib": dict(self.fp_a),  # legacy flat dict
            }
            alerts = []
            mob = {
                "ts": 3000.0,
                "last": self.fp_b,
                "cells": {"367:1850": dict(self.fp_b)},
            }

            rf_watchdog.normalize_mib_baseline(legacy_base)
            self.assertEqual(legacy_base["mib"], {})

            rf_watchdog.check_mib_obs(mob, legacy_base, alerts, 3000.0, db_path=db_path)
            self.assertEqual(legacy_base["mib"], {"367:1850": self.fp_b})
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0]["rule"], "MIB_BASELINE")
            self.assertEqual(alerts[0]["sev"], "INFO")


if __name__ == "__main__":
    unittest.main()
