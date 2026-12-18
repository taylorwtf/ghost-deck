#!/usr/bin/env python3
"""Real-process tests for LTE state locking, per-cell MIB/paging attribution, SIM preservation, and QCSuper rotation."""

import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
LTE_DIR = os.path.join(DECK_DIR, "lte")
for _p in (DECK_DIR, LTE_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import lte_decode  # noqa: E402
import lte_watch  # noqa: E402


def _dlf_record(log_type, body, qc_q=0x0010000000000000):
    return struct.pack("<HHQ", len(body) + 12, log_type, qc_q) + body


def _rrc_ota_body(pci, earfcn, chtype, msg, ev=20, sfn=100):
    hdr = struct.pack("<BBBBH", ev, 14, 0, 0, pci)
    sub = struct.pack("<IHBH", earfcn, sfn, chtype, len(msg))
    return hdr + sub + msg


class _TaggedAsnMsg:
    """Lightweight APER-compatible decoder object for offline DLF tests."""

    def __init__(self, prefix):
        self.prefix = prefix
        self._val = None

    def from_aper(self, data):
        if not data.startswith(self.prefix):
            raise ValueError("prefix mismatch")
        self._val = json.loads(data[len(self.prefix):].decode("utf-8"))

    def get_val(self):
        return self._val


class _TaggedRRCSpec:
    def __init__(self):
        self.BCCH_BCH_Message = _TaggedAsnMsg(b"MIB:")
        self.PCCH_Message = _TaggedAsnMsg(b"PCCH:")
        self.BCCH_DL_SCH_Message = _TaggedAsnMsg(b"SIB1:")


def _make_mib_msg(dl_bw="n100", phich="oneSixth"):
    payload = {
        "message": {
            "dl-Bandwidth": dl_bw,
            "phich-Config": {"phich-Resource": phich},
            "schedulingInfoSIB1-BR-r13": 0,
            "systemInfoUnchanged-BR-r15": False,
            "partEARFCN-r17": ("spare", 0),
        }
    }
    return b"MIB:" + json.dumps(payload).encode("utf-8")


def _make_pcch_msg(num_records):
    payload = {
        "message": (
            "c1",
            (
                "paging",
                {
                    "paging-RecordList": [{"ue-Identity": i} for i in range(num_records)]
                },
            ),
        )
    }
    return b"PCCH:" + json.dumps(payload).encode("utf-8")


def _make_sib1_msg(cell_id, tac, mcc=None, mnc=None):
    payload = {
        "message": {
            "c1": {
                "systemInformationBlockType1": {
                    "criticalExtensions": {
                        "systemInformationBlockType1": {
                            "cellIdentity": cell_id,
                            "trackingAreaCode": tac,
                            "cellAccessRelatedInfo": {
                                "plmn-Identity": {
                                    "plmn-IdentityList": [
                                        {
                                            "mcc": mcc or [3, 1, 0],
                                            "mnc": mnc or [4, 1, 0],
                                        }
                                    ]
                                }
                            },
                        }
                    }
                }
            }
        }
    }
    return b"SIB1:" + json.dumps(payload).encode("utf-8")


class TestLteStateAndRotation(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="lte_state_rot_test_")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.state_dir = os.path.join(self.tmpdir, "state")
        os.makedirs(self.ring_dir, exist_ok=True)
        os.makedirs(self.state_dir, exist_ok=True)

        self._orig_watch = {
            "STATE": lte_watch.STATE,
            "SIDE": lte_watch.SIDE,
            "RING": lte_watch.RING,
            "QCS": lte_watch.QCS,
            "ROTATE_S": lte_watch.ROTATE_S,
            "GRACE_S": lte_watch.GRACE_S,
        }
        self._orig_decode = {
            "RING": lte_decode.RING,
            "RFDB": lte_decode.RFDB,
            "LTE_STATE": lte_decode.LTE_STATE,
            "STATE_F": lte_decode.STATE_F,
            "CELLS_F": lte_decode.CELLS_F,
            "MIB_F": lte_decode.MIB_F,
            "PAGE_F": lte_decode.PAGE_F,
            "PHY_F": lte_decode.PHY_F,
            "_rspec": lte_decode._rspec,
        }

        self.lte_state_path = os.path.join(self.state_dir, "lte_state.json")
        self.rfdb_path = os.path.join(self.tmpdir, "rf.db")

        lte_watch.STATE = self.lte_state_path
        lte_watch.SIDE = os.path.join(self.state_dir, "rf_state.json")
        lte_watch.RING = self.ring_dir

        lte_decode.RING = self.ring_dir
        lte_decode.RFDB = self.rfdb_path
        lte_decode.LTE_STATE = self.lte_state_path
        lte_decode.STATE_F = os.path.join(self.state_dir, "decode_state.json")
        lte_decode.CELLS_F = os.path.join(self.state_dir, "decoded_cells.json")
        lte_decode.MIB_F = os.path.join(self.state_dir, "mib_obs.json")
        lte_decode.PAGE_F = os.path.join(self.state_dir, "paging_obs.json")
        lte_decode.PHY_F = os.path.join(self.state_dir, "phy_rssi.json")
        lte_decode._rspec = _TaggedRRCSpec()

    def tearDown(self):
        for k, v in self._orig_watch.items():
            setattr(lte_watch, k, v)
        for k, v in self._orig_decode.items():
            setattr(lte_decode, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_concurrent_watch_and_decode_state_merges(self):
        """Real concurrent lte_watch and lte_decode processes must serialize lte_state.json updates."""
        dlf_path = os.path.join(self.ring_dir, "cap_001.dlf")
        with open(dlf_path, "wb") as f:
            f.write(
                _dlf_record(
                    lte_decode.LOG_RRC_OTA,
                    _rrc_ota_body(101, 2100, lte_decode.CH_BCCH_DLSCH, b"\x00\x00"),
                )
            )

        watch_script = os.path.join(self.tmpdir, "run_watch_writer.py")
        with open(watch_script, "w") as f:
            f.write(
                "import sys, time\n"
                f"sys.path.insert(0, {LTE_DIR!r})\n"
                "import lte_watch\n"
                f"lte_watch.STATE = {self.lte_state_path!r}\n"
                "st = {'status': 'CAPTURE_ARMED', 'sim': 'READY', 'diag_open': True, 'bytes': 0}\n"
                "for i in range(40):\n"
                "    st['bytes'] = (i + 1) * 1024\n"
                "    st['ts'] = f'iter-{i}'\n"
                "    lte_watch.write_state(st)\n"
                "    time.sleep(0.005)\n"
            )

        decode_script = os.path.join(self.tmpdir, "run_decode_writer.py")
        with open(decode_script, "w") as f:
            f.write(
                "import os, struct, sys, time\n"
                f"sys.path.insert(0, {DECK_DIR!r})\n"
                "import lte_decode\n"
                f"lte_decode.RING = {self.ring_dir!r}\n"
                f"lte_decode.RFDB = {self.rfdb_path!r}\n"
                f"lte_decode.LTE_STATE = {self.lte_state_path!r}\n"
                f"lte_decode.STATE_F = {os.path.join(self.state_dir, 'decode_state.json')!r}\n"
                f"lte_decode.CELLS_F = {os.path.join(self.state_dir, 'decoded_cells.json')!r}\n"
                f"lte_decode.MIB_F = {os.path.join(self.state_dir, 'mib_obs.json')!r}\n"
                f"lte_decode.PAGE_F = {os.path.join(self.state_dir, 'paging_obs.json')!r}\n"
                f"lte_decode.PHY_F = {os.path.join(self.state_dir, 'phy_rssi.json')!r}\n"
                "lte_decode._rspec = False\n"
                f"dlf = {dlf_path!r}\n"
                "for i in range(20):\n"
                "    body = struct.pack('<BBBBHIHBH', 20, 14, 0, 0, 101 + (i % 3), 2100, 100 + i, 0x2e, 2) + b'\\x00\\x00'\n"
                "    rec = struct.pack('<HHQ', len(body) + 12, 0xB0C0, 0x0010000000000000) + body\n"
                "    with open(dlf, 'ab') as fh:\n"
                "        fh.write(rec)\n"
                "    lte_decode.decode_once()\n"
                "    time.sleep(0.01)\n"
            )

        p_watch = subprocess.Popen(
            [sys.executable, watch_script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        p_decode = subprocess.Popen(
            [sys.executable, decode_script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        out_w, err_w = p_watch.communicate(timeout=30)
        out_d, err_d = p_decode.communicate(timeout=30)

        self.assertEqual(p_watch.returncode, 0, f"watch failed: {err_w}")
        self.assertEqual(p_decode.returncode, 0, f"decode failed: {err_d}")
        self.assertNotIn("decode_err", err_d)

        with open(self.lte_state_path) as f:
            final_state = json.load(f)

        self.assertEqual(final_state.get("sim"), "READY")
        self.assertEqual(final_state.get("status"), "CAPTURE_ARMED")
        self.assertTrue(final_state.get("diag_open"))
        self.assertEqual(final_state.get("bytes"), 40 * 1024)
        self.assertEqual(final_state.get("state"), "DIAG_SIB_LIVE")
        self.assertGreaterEqual(len(final_state.get("cells") or []), 3)
        self.assertIn("diag_decode_ts", final_state)

        leftover_tmps = [n for n in os.listdir(self.state_dir) if n.endswith(".tmp")]
        self.assertEqual(leftover_tmps, [])

    def test_first_boot_missing_dir_empty_file_and_tmp_cleanup(self):
        """Missing parent dirs, empty lte_state.json, and serialization errors must be handled cleanly."""
        nested_state = os.path.join(self.tmpdir, "nested", "dir", "lte_state.json")
        lte_watch.STATE = nested_state
        lte_decode.LTE_STATE = nested_state

        lte_watch.write_state({"sim": "READY", "status": "CAPTURE_ARMED"})
        with open(nested_state) as f:
            self.assertEqual(json.load(f)["sim"], "READY")

        # Empty file on boot must not break either writer
        with open(nested_state, "w") as f:
            f.write("")
        lte_decode.decode_once()
        with open(nested_state) as f:
            self.assertEqual(json.load(f)["state"], "DIAG_SILENT")

        # Serialization failure must unlink orphaned unique .tmp file
        with self.assertRaises(TypeError):
            lte_watch._atomic_write_json(nested_state, {"bad": object()})
        with self.assertRaises(TypeError):
            lte_decode._atomic_write_json(nested_state, {"bad": object()})

        nested_dir = os.path.dirname(nested_state)
        leftover_tmps = [n for n in os.listdir(nested_dir) if n.endswith(".tmp")]
        self.assertEqual(leftover_tmps, [])

    def test_per_cell_mib_and_paging_isolation_with_aggregates(self):
        """MIB and paging fields stay scoped to their matching (pci, earfcn) cell while aggregates include LOG_PCCH_V9."""
        dlf_path = os.path.join(self.ring_dir, "cap_multi_cell.dlf")
        records = [
            # Cell A (101, 2100): MIB, SIB1, 2 PCCH logs (2 + 1 recs), and a trailing empty RRC log
            _dlf_record(
                lte_decode.LOG_RRC_OTA,
                _rrc_ota_body(101, 2100, lte_decode.CH_BCCH_BCH, _make_mib_msg("n100", "oneSixth")),
                qc_q=0x0010000000000000,
            ),
            _dlf_record(
                lte_decode.LOG_RRC_OTA,
                _rrc_ota_body(101, 2100, lte_decode.CH_BCCH_DLSCH, _make_sib1_msg(111, 1001)),
                qc_q=0x0010000000100000,
            ),
            _dlf_record(
                lte_decode.LOG_RRC_OTA,
                _rrc_ota_body(101, 2100, lte_decode.CH_PCCH, _make_pcch_msg(2)),
                qc_q=0x0010000000200000,
            ),
            _dlf_record(
                lte_decode.LOG_RRC_OTA,
                _rrc_ota_body(101, 2100, lte_decode.CH_PCCH, _make_pcch_msg(1)),
                qc_q=0x0010000000300000,
            ),
            _dlf_record(
                lte_decode.LOG_RRC_OTA,
                _rrc_ota_body(101, 2100, lte_decode.CH_DL_DCCH, b"\x00\x00"),
                qc_q=0x0010000000400000,
            ),
            # Cell B (202, 5110): SIB1 only — must NOT inherit Cell A's MIB or paging
            _dlf_record(
                lte_decode.LOG_RRC_OTA,
                _rrc_ota_body(202, 5110, lte_decode.CH_BCCH_DLSCH, _make_sib1_msg(222, 2002)),
                qc_q=0x0010000000500000,
            ),
            # Cell C (303, 66786): MIB only — distinct dl_bw, must NOT inherit paging
            _dlf_record(
                lte_decode.LOG_RRC_OTA,
                _rrc_ota_body(303, 66786, lte_decode.CH_BCCH_BCH, _make_mib_msg("n50", "half")),
                qc_q=0x0010000000600000,
            ),
            # Standalone LOG_PCCH_V9 (0xB0CB) without (pci, earfcn): counts toward aggregates only
            _dlf_record(
                lte_decode.LOG_PCCH_V9,
                _make_pcch_msg(4),
                qc_q=0x0010000000700000,
            ),
        ]
        with open(dlf_path, "wb") as f:
            for r in records:
                f.write(r)

        lte_decode.decode_once()

        with open(lte_decode.CELLS_F) as f:
            decoded_cells = {(c["pci"], c["earfcn"]): c for c in json.load(f)}

        self.assertEqual(set(decoded_cells.keys()), {(101, 2100), (202, 5110), (303, 66786)})

        cell_a = decoded_cells[(101, 2100)]
        self.assertEqual(cell_a["mib"]["dl_bw"], "n100")
        self.assertIn("mib_t", cell_a)
        self.assertEqual(cell_a["cell_id"], 111)
        self.assertEqual(cell_a["tac"], 1001)
        self.assertEqual(cell_a["paging_win"], 2)
        self.assertEqual(cell_a["paging_recs"], 3)

        cell_b = decoded_cells[(202, 5110)]
        self.assertEqual(cell_b["cell_id"], 222)
        self.assertEqual(cell_b["tac"], 2002)
        self.assertNotIn("mib", cell_b)
        self.assertNotIn("mib_t", cell_b)
        self.assertNotIn("paging_win", cell_b)
        self.assertNotIn("paging_recs", cell_b)

        cell_c = decoded_cells[(303, 66786)]
        self.assertEqual(cell_c["mib"]["dl_bw"], "n50")
        self.assertIn("mib_t", cell_c)
        self.assertNotIn("paging_win", cell_c)
        self.assertNotIn("paging_recs", cell_c)

        # Aggregate totals: 2 RRC PCCH (3 recs) + 1 LOG_PCCH_V9 (4 recs) = 3 pages, 7 recs
        with open(lte_decode.PAGE_F) as f:
            page_obs = json.load(f)
        self.assertEqual(page_obs["pages"], 3)
        self.assertEqual(page_obs["recs"], 7)

        with open(self.lte_state_path) as f:
            ls = json.load(f)
        self.assertEqual(ls["paging_win"], 3)
        self.assertEqual(ls["paging_recs"], 7)

        conn = sqlite3.connect(self.rfdb_path)
        try:
            paging_rows = conn.execute("SELECT n, recs FROM paging").fetchall()
            self.assertEqual(paging_rows, [(3, 7)])
        finally:
            conn.close()

    def test_sim_ready_preserved_in_lte_state_and_rfdb(self):
        """lte_decode must preserve lte_watch's real SIM state in lte_state.json and rf.db."""
        lte_watch.write_state(
            {"sim": "READY", "status": "CAPTURE_ARMED", "bytes": 8192, "diag_open": True}
        )

        dlf_path = os.path.join(self.ring_dir, "cap_sim.dlf")
        with open(dlf_path, "wb") as f:
            f.write(
                _dlf_record(
                    lte_decode.LOG_RRC_OTA,
                    _rrc_ota_body(101, 2100, lte_decode.CH_BCCH_DLSCH, _make_sib1_msg(555, 3003)),
                )
            )

        lte_decode.decode_once()

        with open(self.lte_state_path) as f:
            ls = json.load(f)
        self.assertEqual(ls["sim"], "READY")
        self.assertEqual(ls["status"], "CAPTURE_ARMED")
        self.assertEqual(ls["bytes"], 8192)
        self.assertEqual(ls["state"], "DIAG_SIB_LIVE")

        conn = sqlite3.connect(self.rfdb_path)
        try:
            sim_rows = conn.execute("SELECT sim FROM cells").fetchall()
            self.assertEqual(sim_rows, [("READY",)])
        finally:
            conn.close()

        # When lte_state.json is absent, rf.db records UNKNOWN and lte_state.json has no hardcoded ABSENT
        os.unlink(self.lte_state_path)
        lte_decode.decode_once()
        with open(self.lte_state_path) as f:
            ls2 = json.load(f)
        self.assertNotIn("sim", ls2)

        conn = sqlite3.connect(self.rfdb_path)
        try:
            sim_rows = conn.execute("SELECT sim FROM cells ORDER BY rowid").fetchall()
            self.assertEqual(sim_rows, [("READY",), ("UNKNOWN",)])
        finally:
            conn.close()

    def test_graceful_sigint_rotation_with_real_child_script(self):
        """QCSuper rotation sends SIGINT first so the child runs KeyboardInterrupt/on_deinit cleanup."""
        marker = os.path.join(self.tmpdir, "deinit_marker.txt")
        child_script = os.path.join(self.tmpdir, "qcsuper.py")
        with open(child_script, "w") as f:
            f.write(
                "import time, sys\n"
                f"marker = {marker!r}\n"
                "try:\n"
                "    while True:\n"
                "        time.sleep(0.05)\n"
                "except KeyboardInterrupt:\n"
                "    with open(marker, 'w') as fh:\n"
                "        fh.write('on_deinit_ok')\n"
                "    sys.exit(0)\n"
            )

        t0 = time.monotonic()
        rotated = lte_watch._run_capture_process(
            [sys.executable, "qcsuper.py"],
            cwd=self.tmpdir,
            rotate_s=0.25,
            grace_s=2.0,
        )
        elapsed = time.monotonic() - t0

        self.assertTrue(rotated)
        self.assertLess(elapsed, 2.0)
        self.assertTrue(os.path.exists(marker))
        with open(marker) as f:
            self.assertEqual(f.read(), "on_deinit_ok")

    def test_rotation_escalates_sigterm_then_sigkill_and_guards_exited_process(self):
        """Rotation escalates SIGINT -> SIGTERM -> SIGKILL and guards ProcessLookupError on already-exited child."""
        # 1. Child ignores SIGINT and handles SIGTERM
        term_marker = os.path.join(self.tmpdir, "sigterm_marker.txt")
        term_script = os.path.join(self.tmpdir, "ignore_sigint.py")
        with open(term_script, "w") as f:
            f.write(
                "import signal, sys, time\n"
                f"marker = {term_marker!r}\n"
                "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
                "def _on_term(signum, frame):\n"
                "    with open(marker, 'w') as fh:\n"
                "        fh.write('sigterm_ok')\n"
                "    sys.exit(0)\n"
                "signal.signal(signal.SIGTERM, _on_term)\n"
                "while True:\n"
                "    time.sleep(0.05)\n"
            )

        rotated = lte_watch._run_capture_process(
            [sys.executable, term_script],
            cwd=self.tmpdir,
            rotate_s=0.15,
            grace_s=0.3,
        )
        self.assertTrue(rotated)
        self.assertTrue(os.path.exists(term_marker))
        with open(term_marker) as f:
            self.assertEqual(f.read(), "sigterm_ok")

        # 2. Child ignores both SIGINT and SIGTERM -> must be killed via SIGKILL
        hang_script = os.path.join(self.tmpdir, "ignore_both.py")
        with open(hang_script, "w") as f:
            f.write(
                "import signal, time\n"
                "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "while True:\n"
                "    time.sleep(0.05)\n"
            )

        t0 = time.monotonic()
        rotated = lte_watch._run_capture_process(
            [sys.executable, hang_script],
            cwd=self.tmpdir,
            rotate_s=0.15,
            grace_s=0.25,
        )
        elapsed = time.monotonic() - t0
        self.assertTrue(rotated)
        self.assertLess(elapsed, 2.5)

        # 3. Child already exited before _stop_process_gracefully -> no ProcessLookupError
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait(timeout=5)
        lte_watch._stop_process_gracefully(proc, grace_s=0.2)


if __name__ == "__main__":
    unittest.main()
