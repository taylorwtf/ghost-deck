#!/usr/bin/env python3
"""Unit tests for unified 3GPP TS 36.101 EARFCN tables, JS parity, and modem_log fixes."""

import io
import json
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import lte_bands  # noqa: E402
import modem_log  # noqa: E402


EXPECTED_BANDS = (
    ("B1", 0, 599, 2110.0, 190.0),
    ("B2", 600, 1199, 1930.0, 80.0),
    ("B3", 1200, 1949, 1805.0, 95.0),
    ("B4", 1950, 2399, 2110.0, 400.0),
    ("B5", 2400, 2649, 869.0, 45.0),
    ("B7", 2750, 3449, 2620.0, 120.0),
    ("B8", 3450, 3799, 925.0, 45.0),
    ("B12", 5010, 5179, 729.0, 30.0),
    ("B13", 5180, 5279, 746.0, -31.0),
    ("B14", 5280, 5379, 758.0, -30.0),
    ("B17", 5730, 5849, 734.0, 30.0),
    ("B20", 6150, 6449, 791.0, -41.0),
    ("B25", 8040, 8689, 1930.0, 80.0),
    ("B26", 8690, 9039, 859.0, 45.0),
    ("B28", 9210, 9659, 758.0, 55.0),
    ("B30", 9770, 9869, 2350.0, 45.0),
    ("B38", 37750, 38249, 2570.0, 0.0),
    ("B41", 39650, 41589, 2496.0, 0.0),
    ("B42", 41590, 43589, 3400.0, 0.0),
    ("B43", 43590, 45589, 3600.0, 0.0),
    ("B48", 55240, 56739, 3550.0, 0.0),
    ("B66", 66436, 67335, 2110.0, 400.0),
    ("B71", 68586, 68935, 617.0, -46.0),
)


def _extract_js_fn(html, sig):
    start = html.index(sig)
    brace = html.index("{", start)
    depth = 0
    for idx in range(brace, len(html)):
        ch = html[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return html[start : idx + 1]
    raise AssertionError(f"Unbalanced braces for {sig}")


def _make_sib1_db(path, rows=()):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE IF NOT EXISTS sib1(ts REAL,pci INTEGER,earfcn INTEGER,data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS events(ts REAL,src TEXT,kind TEXT,data TEXT)")
    if rows:
        conn.executemany("INSERT INTO sib1 VALUES(?,?,?,?)", rows)
    conn.commit()
    conn.close()


def _read_jsonl(buf):
    buf.seek(0)
    return [json.loads(line) for line in buf.read().splitlines() if line.strip()]


class TestLteBandsAndJsParity(unittest.TestCase):
    def test_all_23_bands_across_lte_bands_modem_log_and_deck_server(self):
        for band, lo, hi, f_low, duplex in EXPECTED_BANDS:
            mid = (lo + hi) // 2
            for e in (lo, mid, hi):
                expected_dl = round(f_low + 0.1 * (e - lo), 1)
                expected_ul = round(expected_dl - duplex, 1)
                self.assertEqual(lte_bands.band_of(e), band)
                self.assertEqual(modem_log.band_of(e), band)
                self.assertEqual(lte_bands.earfcn_mhz(e), expected_dl)
                self.assertEqual(modem_log.mhz_of(e), expected_dl)
                self.assertEqual(deck_server.earfcn_mhz(e), expected_dl)
                info = lte_bands.band_info(e)
                self.assertEqual(
                    info,
                    {
                        "band": band,
                        "dl_mhz": expected_dl,
                        "ul_mhz": expected_ul,
                        "duplex_mhz": duplex,
                    },
                )
                self.assertEqual(
                    lte_bands.band_freq(band, e),
                    {"dl": "%.1f" % expected_dl, "ul": "%.1f" % expected_ul},
                )

    def test_previously_broken_earfcns(self):
        cases = [
            (1650, "B3", 1850.0),
            (2000, "B4", 2115.0),
            (2750, "B7", 2620.0),
            (5110, "B12", 739.0),
            (66486, "B66", 2115.0),
            (68636, "B71", 622.0),
        ]
        for e, band, dl_mhz in cases:
            self.assertEqual(modem_log.band_of(e), band)
            self.assertEqual(modem_log.mhz_of(e), dl_mhz)
            self.assertEqual(deck_server.earfcn_mhz(e), dl_mhz)

    def test_invalid_and_gap_earfcns(self):
        for bad in (-1, 2650, 2749, 3800, 5009, 5380, 999999, None, True, False, "1650", 1650.5):
            self.assertIsNone(lte_bands.band_of(bad))
            self.assertIsNone(lte_bands.earfcn_mhz(bad))
            self.assertIsNone(lte_bands.band_info(bad))
            self.assertIsNone(modem_log.band_of(bad))
            self.assertIsNone(modem_log.mhz_of(bad))
            self.assertIsNone(deck_server.earfcn_mhz(bad))

    def test_index_html_band_functions_es5_and_exact_node_parity(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not installed")
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()
        band_of_src = _extract_js_fn(html, "function bandOf(e)")
        band_freq_src = _extract_js_fn(html, "function bandFreq(band,e)")
        for fn_src in (band_of_src, band_freq_src):
            for pat, label in (
                (r"\bconst\b", "const"),
                (r"\blet\b", "let"),
                (r"=>", "arrow function"),
                (r"`", "template literal"),
                (r"\?\.", "optional chaining"),
                (r"\?\?", "nullish coalescing"),
            ):
                self.assertIsNone(re.search(pat, fn_src), f"ES5 violation ({label}) in {fn_src}")

        test_earfcns = []
        for _b, lo, hi, _fl, _d in EXPECTED_BANDS:
            test_earfcns.extend([lo, (lo + hi) // 2, hi])
        test_earfcns.extend([-1, 2650, 2749, 3800, 5009, 5380, 999999, None, True, False, "1650", 1650.5])

        driver = (
            band_of_src
            + "\n"
            + band_freq_src
            + "\n"
            + "var inputs = "
            + json.dumps(test_earfcns)
            + ";\n"
            + "var out = inputs.map(function(e){\n"
            + "  var b = bandOf(e);\n"
            + "  var f = bandFreq(b, e);\n"
            + "  return {e: e, band: b, freq: f};\n"
            + "});\n"
            + "console.log(JSON.stringify(out));\n"
        )
        proc = subprocess.run([node_bin, "-e", driver], capture_output=True, text=True, check=True, timeout=10)
        rows = json.loads(proc.stdout)
        self.assertEqual(len(rows), len(test_earfcns))
        for item, e in zip(rows, test_earfcns):
            py_band = lte_bands.band_of(e)
            expected_js_band = py_band if py_band is not None else "?"
            self.assertEqual(item["band"], expected_js_band, f"band mismatch for {e!r}")
            expected_js_freq = lte_bands.band_freq(py_band, e) if py_band is not None else None
            self.assertEqual(item["freq"], expected_js_freq, f"freq mismatch for {e!r}")


class TestModemLogFixes(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_modem_log_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.edge_dir = os.path.join(self.tmpdir, "edge")
        self.ring_a = os.path.join(self.tmpdir, "ring_a")
        self.ring_b = os.path.join(self.tmpdir, "ring_b")
        os.makedirs(self.edge_dir, exist_ok=True)
        os.makedirs(self.ring_a, exist_ok=True)
        os.makedirs(self.ring_b, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _run_cycle(self, state, t0, cells_new=None, phy=None):
        buf = io.StringIO()
        scan_ret = (cells_new if cells_new is not None else {}, phy)
        with (
            mock.patch.object(modem_log, "RFDB", self.db_path),
            mock.patch.object(modem_log, "EDGE", self.edge_dir),
            mock.patch.object(modem_log, "RING_DIRS", (self.ring_a, self.ring_b)),
            mock.patch.object(modem_log, "scan_ring_dirs", return_value=scan_ret),
        ):
            changes = modem_log.run_cycle(state, buf, t0=t0)
        return changes, _read_jsonl(buf)

    def test_sib1_batch_consumption_same_timestamp_no_drops_and_db_recreate_reset(self):
        _make_sib1_db(
            self.db_path,
            rows=[
                (1000.0, 10, 1650, json.dumps({"cell_id": 101, "tac": 1, "mcc": "310", "mnc": "410"})),
                (1000.0, 20, 2000, json.dumps({"cell_id": 102, "tac": 2, "mcc": "310", "mnc": "410"})),
                (1000.0, 30, 5110, json.dumps({"cell_id": 103, "tac": 3, "mcc": "310", "mnc": "410"})),
            ],
        )
        state = {"off": {}, "cells_seen": {}}
        _, recs1 = self._run_cycle(state, t0=1010.0)
        sib1_recs = [r for r in recs1 if r["type"] == "sib1"]
        self.assertEqual(len(sib1_recs), 3)
        self.assertEqual([r["cell_id"] for r in sib1_recs], [101, 102, 103])
        self.assertEqual([(r["band"], r["dl_mhz"]) for r in sib1_recs], [("B3", 1850.0), ("B4", 2115.0), ("B12", 739.0)])
        self.assertEqual(state["last_sib1_rowid"], 3)

        conn = sqlite3.connect(self.db_path)
        evts = conn.execute("SELECT kind, data FROM events WHERE kind='modem_sib1'").fetchall()
        conn.close()
        self.assertEqual(len(evts), 3)

        # Second cycle with no new rows emits zero duplicates.
        _, recs2 = self._run_cycle(state, t0=1040.0)
        self.assertEqual([r for r in recs2 if r["type"] == "sib1"], [])

        # Recreate rf.db with fewer rows (rowid 1..2) -> cursor resets cleanly.
        os.unlink(self.db_path)
        _make_sib1_db(
            self.db_path,
            rows=[
                (1050.0, 40, 66486, json.dumps({"cell_id": 201, "tac": 4, "mcc": "310", "mnc": "260"})),
                (1050.0, 50, 68636, json.dumps({"cell_id": 202, "tac": 5, "mcc": "310", "mnc": "260"})),
            ],
        )
        _, recs3 = self._run_cycle(state, t0=1060.0)
        sib1_recs3 = [r for r in recs3 if r["type"] == "sib1"]
        self.assertEqual([r["cell_id"] for r in sib1_recs3], [201, 202])
        self.assertEqual(state["last_sib1_rowid"], 2)

    def test_sib1_legacy_state_without_last_sib1_rowid_migrates_without_reemit(self):
        _make_sib1_db(
            self.db_path,
            rows=[
                (900.0, 10, 1650, json.dumps({"cell_id": 1})),
                (1000.0, 20, 2000, json.dumps({"cell_id": 2})),
                (1005.0, 30, 5110, json.dumps({"cell_id": 3})),
                (1005.0, 40, 2750, json.dumps({"cell_id": 4})),
            ],
        )
        # Legacy state has only last_sib1_ts, no last_sib1_rowid.
        state = {"off": {}, "cells_seen": {}, "last_sib1_ts": 1000.0}
        _, recs = self._run_cycle(state, t0=1010.0)
        sib1_recs = [r for r in recs if r["type"] == "sib1"]
        self.assertEqual([r["cell_id"] for r in sib1_recs], [3, 4])
        self.assertEqual(state["last_sib1_rowid"], 4)

    def test_first_discovery_records_exact_recs_and_accumulates(self):
        _make_sib1_db(self.db_path)
        state = {"off": {}, "cells_seen": {}}
        _, recs1 = self._run_cycle(
            state,
            t0=2000.0,
            cells_new={(123, 1650): {"ch": "BCCH_BCH", "recs": 7}},
        )
        self.assertEqual(state["cells_seen"]["123:1650"]["recs"], 7)
        cell_new = [r for r in recs1 if r["type"] == "cell_new"]
        self.assertEqual(len(cell_new), 1)
        self.assertEqual(cell_new[0]["recs"], 7)
        self.assertEqual(cell_new[0]["band"], "B3")
        self.assertEqual(cell_new[0]["dl_mhz"], 1850.0)

        # Second cycle with M=5 records -> total 12.
        _, recs2 = self._run_cycle(
            state,
            t0=2030.0,
            cells_new={(123, 1650): {"ch": "BCCH_BCH", "recs": 5}},
        )
        self.assertEqual(state["cells_seen"]["123:1650"]["recs"], 12)
        self.assertEqual([r for r in recs2 if r["type"] == "cell_new"], [])

    def test_seeded_cell_clears_seed_on_live_observation_and_ages_out(self):
        _make_sib1_db(self.db_path)
        state = {
            "off": {},
            "cells_seen": {
                "77:5110": {"last": 1000.0, "recs": 0, "seed": True},
                "88:5110": {"last": 1000.0, "recs": 0, "seed": True},
            },
        }
        # While seeded and unseen live, neither cell ages out even after GONE_AFTER_S.
        _, recs1 = self._run_cycle(state, t0=1000.0 + modem_log.GONE_AFTER_S + 10.0)
        self.assertEqual([r for r in recs1 if r["type"] == "cell_gone"], [])
        self.assertIn("77:5110", state["cells_seen"])
        self.assertIn("88:5110", state["cells_seen"])

        # Cell 77:5110 gets a live sighting -> seed flag is cleared, recs updated.
        t_live = 3000.0
        self._run_cycle(
            state,
            t0=t_live,
            cells_new={(77, 5110): {"ch": "BCCH_DL_SCH", "recs": 3}},
        )
        self.assertNotIn("seed", state["cells_seen"]["77:5110"])
        self.assertEqual(state["cells_seen"]["77:5110"]["recs"], 3)
        self.assertTrue(state["cells_seen"]["88:5110"].get("seed"))

        # After GONE_AFTER_S without further sightings, 77:5110 emits cell_gone and is removed,
        # while still-seeded 88:5110 remains.
        _, recs3 = self._run_cycle(state, t0=t_live + modem_log.GONE_AFTER_S + 1.0)
        gone = [r for r in recs3 if r["type"] == "cell_gone"]
        self.assertEqual(len(gone), 1)
        self.assertEqual(gone[0]["pci"], 77)
        self.assertEqual(gone[0]["earfcn"], 5110)
        self.assertEqual(gone[0]["band"], "B12")
        self.assertNotIn("77:5110", state["cells_seen"])
        self.assertIn("88:5110", state["cells_seen"])

    def test_scan_ring_dirs_prunes_deleted_files_only_for_readable_dirs_and_closes_handles(self):
        keep_dlf = os.path.join(self.ring_a, "keep.dlf")
        del_dlf = os.path.join(self.ring_a, "deleted.dlf")
        unreadable_dir = os.path.join(self.tmpdir, "missing_ring")
        unreadable_dlf = os.path.join(unreadable_dir, "preserved.dlf")

        with open(keep_dlf, "wb") as f:
            f.write(b"\x00" * 16)
        with open(del_dlf, "wb") as f:
            f.write(b"\x00" * 16)

        state = {"off": {unreadable_dlf: 128}}
        with mock.patch.object(modem_log, "RING_DIRS", (self.ring_a, unreadable_dir)):
            modem_log.scan_ring_dirs(state)
        self.assertIn(keep_dlf, state["off"])
        self.assertIn(del_dlf, state["off"])
        self.assertEqual(state["off"][unreadable_dlf], 128)

        # Delete del_dlf and rescan -> del_dlf pruned, keep_dlf & unreadable_dlf kept.
        os.unlink(del_dlf)
        with mock.patch.object(modem_log, "RING_DIRS", (self.ring_a, unreadable_dir)):
            modem_log.scan_ring_dirs(state)
        self.assertIn(keep_dlf, state["off"])
        self.assertNotIn(del_dlf, state["off"])
        self.assertEqual(state["off"][unreadable_dlf], 128)

        # Mid-read error closes file handle cleanly via context manager.
        err_dlf = os.path.join(self.ring_a, "err.dlf")
        rec_hdr = struct.pack("<HHQ", 20, modem_log.LOG_RRC_OTA, 0)
        with open(err_dlf, "wb") as f:
            f.write(rec_hdr + b"\x00" * 8)

        opened = []
        real_open = open

        class _BoomFile:
            def __init__(self, inner):
                self._inner = inner
                self.closed = False

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.closed = True
                self._inner.close()

            def seek(self, *args):
                return self._inner.seek(*args)

            def read(self, *args):
                raise OSError("simulated mid-read failure")

        def tracking_open(path, mode="r", *args, **kwargs):
            fh = real_open(path, mode, *args, **kwargs)
            if path == err_dlf and "b" in mode:
                bf = _BoomFile(fh)
                opened.append(bf)
                return bf
            return fh

        with (
            mock.patch.object(modem_log, "RING_DIRS", (self.ring_a,)),
            mock.patch("builtins.open", side_effect=tracking_open),
        ):
            modem_log.scan_ring_dirs(state)
        self.assertEqual(len(opened), 1)
        self.assertTrue(opened[0].closed)


if __name__ == "__main__":
    unittest.main()
