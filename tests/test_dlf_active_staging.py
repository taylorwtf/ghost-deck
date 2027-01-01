import hashlib
import io
import json
import os
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
LTE_DIR = os.path.join(DECK_DIR, "lte")
for _p in (DECK_DIR, LTE_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import deck_server
import ld_test
import lte_decode
import lte_watch


def _dlf_packet(log_code, body, q_ts=None):
    if q_ts is None:
        q_ts = ((1700000000 - lte_decode.QC_EPOCH) * 50) << 20
    return struct.pack("<HHQ", 12 + len(body), log_code, q_ts) + body


def _phy_body(rssi_dbm, total_len=200):
    buf = bytearray(total_len)
    buf[lte_decode.PHY_RSSI_OFF] = rssi_dbm & 0xFF
    return bytes(buf)


def _rrc_ota_body(pci, earfcn, sfn, chtype, msg, ev=2):
    hdr = struct.pack("<BBBBH", ev, 13, 0, 0, pci)
    sub = struct.pack("<HHBH", earfcn, sfn, chtype, len(msg))
    return hdr + sub + msg


def _fake_adec(cls_name, msg, maxoff=3):
    if cls_name == "BCCH_BCH_Message" and msg.startswith(b"MIB_"):
        return {
            "message": {
                "dl-Bandwidth": "n50",
                "phich-Config": {"phich-Resource": "one"},
                "schedulingInfoSIB1-BR-r13": 0,
                "systemInfoUnchanged-BR-r15": False,
                "partEARFCN-r17": ("n0", 0),
            }
        }
    if cls_name == "PCCH_Message" and msg.startswith(b"PCCH_"):
        return {
            "message": (
                "c1",
                ("paging", {"pagingRecordList": [{"ue": 1}, {"ue": 2}]}),
            )
        }
    if cls_name == "BCCH_DL_SCH_Message" and msg.startswith(b"SIB1_"):
        cell_id = int(msg.split(b"_", 1)[1])
        return {
            "message": (
                "c1",
                (
                    "systemInformationBlockType1",
                    {
                        "cellAccessRelatedInfo": {
                            "cellIdentity": (cell_id, 28),
                            "trackingAreaCode": (42, 16),
                            "plmn-IdentityList": [
                                {"plmn-Identity": {"mcc": [3, 1, 0], "mnc": [4, 1, 0]}}
                            ],
                        }
                    },
                ),
            )
        }
    return None


class _FailingCommitConn:
    def __init__(self, real_conn):
        self._real = real_conn

    @property
    def in_transaction(self):
        return self._real.in_transaction

    def execute(self, sql, *args, **kwargs):
        if sql.strip().upper() == "COMMIT":
            raise sqlite3.OperationalError("simulated commit failure")
        return self._real.execute(sql, *args, **kwargs)

    def executemany(self, sql, params):
        return self._real.executemany(sql, params)

    def close(self):
        return self._real.close()


class TestDlfActiveStaging(unittest.TestCase):
    def _run_in_mod_env(self, mod, fn):
        with tempfile.TemporaryDirectory() as td:
            ring_dir = os.path.join(td, "ring")
            os.makedirs(ring_dir, exist_ok=True)
            db_path = os.path.join(td, "rf.db")
            paths = {
                "RING": ring_dir,
                "RFDB": db_path,
                "PHY_F": os.path.join(td, "phy_rssi.json"),
                "LTE_STATE": os.path.join(td, "lte_state.json"),
                "STATE_F": os.path.join(td, "decode_state.json"),
                "CELLS_F": os.path.join(td, "decoded_cells.json"),
                "MIB_F": os.path.join(td, "mib_obs.json"),
                "PAGE_F": os.path.join(td, "paging_obs.json"),
            }
            if hasattr(mod, "RINGS"):
                paths["RINGS"] = [ring_dir]
            if hasattr(mod, "RF_STATE"):
                paths["RF_STATE"] = os.path.join(td, "rf_state.json")

            orig_sha_cache = dict(mod._sha_cache)
            mod._sha_cache.clear()
            try:
                def run_decode(fail_on_commit=False):
                    out, err = io.StringIO(), io.StringIO()
                    real_connect = sqlite3.connect

                    def patched_connect(*a, **kw):
                        conn = real_connect(*a, **kw)
                        return _FailingCommitConn(conn) if fail_on_commit else conn

                    with mock.patch.multiple(mod, **paths), \
                         mock.patch.object(mod, "_adec", side_effect=_fake_adec), \
                         mock.patch.object(mod.sqlite3, "connect", side_effect=patched_connect), \
                         redirect_stdout(out), \
                         redirect_stderr(err):
                        res = mod.decode_once()
                    return res, out.getvalue(), err.getvalue()

                fn(mod, ring_dir, db_path, paths, run_decode)
            finally:
                mod._sha_cache.clear()
                mod._sha_cache.update(orig_sha_cache)

    def test_split_dlf_records_hold_offset_and_decode_on_pass2(self):
        for mod in (lte_decode, ld_test):
            for suffix in (".dlf.active", ".dlf"):
                with self.subTest(module=mod.__name__, suffix=suffix):
                    def _run(m, ring_dir, db_path, paths, run_decode):
                        base_q = ((1700000000 - lte_decode.QC_EPOCH) * 50) << 20
                        rec1_phy = _dlf_packet(m.LOG_PHY_SERING, _phy_body(-85), q_ts=base_q)
                        # Split PHY record: write header + 25 bytes (> PHY_RSSI_OFF+1) on Pass 1
                        rec2_phy = _dlf_packet(m.LOG_PHY_SERING, _phy_body(-77), q_ts=base_q + (1 << 16))
                        # Split RRC SIB1 record
                        rec3_rrc = _dlf_packet(
                            m.LOG_RRC_OTA,
                            _rrc_ota_body(101, 2100, 10, m.CH_BCCH_DLSCH, b"SIB1_7001"),
                            q_ts=base_q + (2 << 16),
                        )

                        fname = "cap_split.pcap" + suffix
                        fpath = os.path.join(ring_dir, fname)
                        key = f"{ring_dir}:{fname}" if hasattr(m, "RINGS") else fname

                        # Pass 1: complete rec1_phy + partial rec2_phy (header + 25B of 200B body)
                        part1_len = 12 + 25
                        with open(fpath, "wb") as fh:
                            fh.write(rec1_phy + rec2_phy[:part1_len])

                        run_decode()

                        with open(paths["STATE_F"], "r", encoding="utf-8") as sf:
                            st1 = json.load(sf)
                        # Offset must hold at len(rec1_phy), NOT advance past partial rec2_phy
                        self.assertEqual(st1["offsets"][key], len(rec1_phy))

                        conn = sqlite3.connect(db_path)
                        try:
                            rssis1 = [r[0] for r in conn.execute("SELECT rssi FROM phy").fetchall()]
                            self.assertEqual(rssis1, [-85])  # partial -77 must NOT be decoded
                            manifest1 = conn.execute("SELECT path FROM ring_manifest").fetchall()
                            if suffix == ".dlf.active":
                                self.assertEqual(manifest1, [])
                        finally:
                            conn.close()

                        # Pass 2: complete rec2_phy + partial rec3_rrc (header + 8B of body)
                        with open(fpath, "ab") as fh:
                            fh.write(rec2_phy[part1_len:] + rec3_rrc[:20])

                        run_decode()

                        with open(paths["STATE_F"], "r", encoding="utf-8") as sf:
                            st2 = json.load(sf)
                        self.assertEqual(st2["offsets"][key], len(rec1_phy) + len(rec2_phy))

                        conn = sqlite3.connect(db_path)
                        try:
                            rssis2 = [r[0] for r in conn.execute("SELECT rssi FROM phy").fetchall()]
                            self.assertEqual(rssis2, [-85, -77])
                            sib1_count = conn.execute("SELECT COUNT(*) FROM sib1").fetchone()[0]
                            self.assertEqual(sib1_count, 0)
                        finally:
                            conn.close()

                        # Pass 3: complete rec3_rrc
                        with open(fpath, "ab") as fh:
                            fh.write(rec3_rrc[20:])

                        full_blob = rec1_phy + rec2_phy + rec3_rrc
                        with mock.patch.object(m, "_sha256_file", wraps=m._sha256_file) as spy_sha:
                            run_decode()
                            self.assertEqual(spy_sha.call_count, 0)

                        with open(paths["STATE_F"], "r", encoding="utf-8") as sf:
                            st3 = json.load(sf)
                        self.assertEqual(st3["offsets"][key], len(full_blob))

                        conn = sqlite3.connect(db_path)
                        try:
                            sib1_rows = conn.execute("SELECT pci, data FROM sib1").fetchall()
                            self.assertEqual(len(sib1_rows), 1)
                            self.assertEqual(sib1_rows[0][0], 101)
                            self.assertEqual(json.loads(sib1_rows[0][1])["cell_id"], 7001)
                            manifest_rows = conn.execute(
                                "SELECT path, size, sha FROM ring_manifest"
                            ).fetchall()
                            if suffix == ".dlf.active":
                                self.assertEqual(manifest_rows, [])
                            else:
                                expected_sha = hashlib.sha256(full_blob).hexdigest()[:32]
                                self.assertEqual(manifest_rows, [(fname, len(full_blob), expected_sha)])
                        finally:
                            conn.close()

                    self._run_in_mod_env(mod, _run)

    def test_active_never_seals_and_atomic_rename_carries_offset_without_duplicates(self):
        for mod in (lte_decode, ld_test):
            for restart_before_rename in (False, True):
                with self.subTest(module=mod.__name__, restart=restart_before_rename):
                    def _run(m, ring_dir, db_path, paths, run_decode):
                        base_q = ((1700000000 - lte_decode.QC_EPOCH) * 50) << 20
                        chunk1 = b"".join([
                            _dlf_packet(m.LOG_PHY_SERING, _phy_body(-82), q_ts=base_q),
                            _dlf_packet(
                                m.LOG_RRC_OTA,
                                _rrc_ota_body(201, 2100, 1, m.CH_BCCH_BCH, b"MIB_1"),
                                q_ts=base_q + (1 << 16),
                            ),
                            _dlf_packet(
                                m.LOG_RRC_OTA,
                                _rrc_ota_body(201, 2100, 2, m.CH_PCCH, b"PCCH_1"),
                                q_ts=base_q + (2 << 16),
                            ),
                            _dlf_packet(
                                m.LOG_RRC_OTA,
                                _rrc_ota_body(201, 2100, 3, m.CH_BCCH_DLSCH, b"SIB1_9001"),
                                q_ts=base_q + (3 << 16),
                            ),
                        ])

                        active_name = "cap_20261231_120000.pcap.dlf.active"
                        final_name = "cap_20261231_120000.pcap.dlf"
                        active_path = os.path.join(ring_dir, active_name)
                        final_path = os.path.join(ring_dir, final_name)

                        with open(active_path, "wb") as fh:
                            fh.write(chunk1)

                        # Pass 1: active capture decodes live telemetry, produces zero ring_manifest rows
                        run_decode()

                        conn = sqlite3.connect(db_path)
                        try:
                            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ring_manifest").fetchone()[0], 0)
                            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sib1").fetchone()[0], 1)
                            self.assertEqual(conn.execute("SELECT COUNT(*) FROM phy").fetchone()[0], 1)
                            self.assertEqual(conn.execute("SELECT COUNT(*) FROM mib").fetchone()[0], 1)
                            self.assertEqual(conn.execute("SELECT COUNT(*) FROM paging").fetchone()[0], 1)
                            self.assertEqual(conn.execute("SELECT COUNT(*) FROM cells").fetchone()[0], 1)
                        finally:
                            conn.close()

                        if restart_before_rename:
                            m._sha_cache.clear()
                            chunk2 = _dlf_packet(m.LOG_PHY_SERING, _phy_body(-79), q_ts=base_q + (4 << 16))
                            with open(active_path, "ab") as fh:
                                fh.write(chunk2)
                            full_blob = chunk1 + chunk2
                        else:
                            full_blob = chunk1

                        # Atomic rename on rotation preserves inode
                        os.replace(active_path, final_path)

                        # Pass 2: seals immediately into ring_manifest, zero duplicate rows
                        with mock.patch.object(m, "_sha256_file", wraps=m._sha256_file) as spy_sha:
                            run_decode()
                            self.assertEqual(spy_sha.call_count, 1 if restart_before_rename else 0)

                        expected_sha = hashlib.sha256(full_blob).hexdigest()[:32]
                        conn = sqlite3.connect(db_path)
                        try:
                            manifest_rows = conn.execute(
                                "SELECT path, size, sha FROM ring_manifest"
                            ).fetchall()
                            self.assertEqual(manifest_rows, [(final_name, len(full_blob), expected_sha)])
                            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sib1").fetchone()[0], 1)
                            self.assertEqual(
                                conn.execute("SELECT COUNT(*) FROM phy").fetchone()[0],
                                2 if restart_before_rename else 1,
                            )
                            self.assertEqual(conn.execute("SELECT COUNT(*) FROM mib").fetchone()[0], 1)
                            self.assertEqual(conn.execute("SELECT COUNT(*) FROM paging").fetchone()[0], 1)
                            self.assertEqual(conn.execute("SELECT COUNT(*) FROM cells").fetchone()[0], 1)
                        finally:
                            conn.close()

                        # Stale .dlf.active offset key should be retired
                        with open(paths["STATE_F"], "r", encoding="utf-8") as sf:
                            st_final = json.load(sf)
                        active_key = f"{ring_dir}:{active_name}" if hasattr(m, "RINGS") else active_name
                        final_key = f"{ring_dir}:{final_name}" if hasattr(m, "RINGS") else final_name
                        self.assertNotIn(active_key, st_final["offsets"])
                        self.assertEqual(st_final["offsets"][final_key], len(full_blob))

                    self._run_in_mod_env(mod, _run)

    def test_truncated_trailing_packet_seals_after_rename_to_dlf(self):
        for mod in (lte_decode, ld_test):
            with self.subTest(module=mod.__name__):
                def _run(m, ring_dir, db_path, paths, run_decode):
                    base_q = ((1700000000 - lte_decode.QC_EPOCH) * 50) << 20
                    good_rec = _dlf_packet(m.LOG_PHY_SERING, _phy_body(-86), q_ts=base_q)
                    trunc_rec = struct.pack("<HHQ", 64, m.LOG_PHY_SERING, base_q + (1 << 16)) + b"\x00" * 10
                    blob = good_rec + trunc_rec

                    active_path = os.path.join(ring_dir, "cap_trunc.pcap.dlf.active")
                    final_path = os.path.join(ring_dir, "cap_trunc.pcap.dlf")
                    with open(active_path, "wb") as fh:
                        fh.write(blob)

                    # Pass 1 while active: decodes good_rec, does NOT seal
                    run_decode()
                    conn = sqlite3.connect(db_path)
                    try:
                        self.assertEqual(conn.execute("SELECT COUNT(*) FROM ring_manifest").fetchone()[0], 0)
                        self.assertEqual(conn.execute("SELECT COUNT(*) FROM phy").fetchone()[0], 1)
                    finally:
                        conn.close()

                    # Rename to .dlf (writer died leaving truncated trailing packet)
                    os.replace(active_path, final_path)
                    with mock.patch.object(m, "_sha256_file", wraps=m._sha256_file) as spy_sha:
                        run_decode()
                        self.assertEqual(spy_sha.call_count, 1)

                    expected_sha = hashlib.sha256(blob).hexdigest()[:32]
                    conn = sqlite3.connect(db_path)
                    try:
                        rows = conn.execute("SELECT path, size, sha FROM ring_manifest").fetchall()
                        self.assertEqual(rows, [("cap_trunc.pcap.dlf", len(blob), expected_sha)])
                        self.assertEqual(conn.execute("SELECT COUNT(*) FROM phy").fetchone()[0], 1)
                    finally:
                        conn.close()

                self._run_in_mod_env(mod, _run)

    def test_rollback_after_rename_preserves_inode_offset_and_retries_cleanly(self):
        def _run(m, ring_dir, db_path, paths, run_decode):
            base_q = ((1700000000 - lte_decode.QC_EPOCH) * 50) << 20
            rec1 = _dlf_packet(m.LOG_PHY_SERING, _phy_body(-84), q_ts=base_q)
            rec2 = _dlf_packet(m.LOG_PHY_SERING, _phy_body(-76), q_ts=base_q + (1 << 16))
            active_path = os.path.join(ring_dir, "cap_rb.pcap.dlf.active")
            final_path = os.path.join(ring_dir, "cap_rb.pcap.dlf")
            with open(active_path, "wb") as fh:
                fh.write(rec1)

            # Pass 1 succeeds on .dlf.active
            _, _, err1 = run_decode(fail_on_commit=False)
            self.assertEqual(err1, "")

            # Append rec2 and rename to .dlf
            with open(active_path, "ab") as fh:
                fh.write(rec2)
            os.replace(active_path, final_path)

            # Pass 2 fails on SQLite COMMIT -> offsets/inode_offsets/sha must not advance
            _, _, err2 = run_decode(fail_on_commit=True)
            self.assertIn("db_err", err2)

            # Pass 3 succeeds -> rec2 written once, rec1 not duplicated, manifest sealed
            _, _, err3 = run_decode(fail_on_commit=False)
            self.assertEqual(err3, "")

            conn = sqlite3.connect(db_path)
            try:
                rssis = [r[0] for r in conn.execute("SELECT rssi FROM phy ORDER BY ts").fetchall()]
                self.assertEqual(rssis, [-84, -76])
                manifest = conn.execute("SELECT path, size FROM ring_manifest").fetchall()
                self.assertEqual(manifest, [("cap_rb.pcap.dlf", len(rec1) + len(rec2))])
            finally:
                conn.close()

        self._run_in_mod_env(lte_decode, _run)

    def test_lte_watch_stages_active_renames_on_exit_and_promotes_orphans(self):
        with tempfile.TemporaryDirectory() as td:
            ring_dir = os.path.join(td, "ring")
            os.makedirs(ring_dir, exist_ok=True)
            # Plant an orphaned .dlf.active file from a crashed prior run
            orphan_active = os.path.join(ring_dir, "cap_20260101_000000.pcap.dlf.active")
            orphan_final = os.path.join(ring_dir, "cap_20260101_000000.pcap.dlf")
            orphan_payload = _dlf_packet(lte_decode.LOG_PHY_SERING, _phy_body(-88))
            with open(orphan_active, "wb") as fh:
                fh.write(orphan_payload)

            # Also plant a symlink with .dlf.active suffix; promote must ignore non-regular files
            symlink_target = os.path.join(td, "outside.dlf")
            with open(symlink_target, "wb") as fh:
                fh.write(b"outside")
            symlink_active = os.path.join(ring_dir, "cap_symlink.pcap.dlf.active")
            os.symlink(symlink_target, symlink_active)

            stop_event = threading.Event()
            observed_cmds = []

            def fake_run_capture_window(cmd, timeout_s, cwd=None, stop_event=None):
                observed_cmds.append(list(cmd))
                # Orphan must already be promoted before new capture window launches
                self.assertFalse(os.path.exists(orphan_active))
                self.assertTrue(os.path.exists(orphan_final))
                dlf_arg = cmd[cmd.index("--dlf-dump") + 1]
                self.assertTrue(dlf_arg.endswith(".pcap.dlf.active"))
                with open(dlf_arg, "wb") as fh:
                    fh.write(_dlf_packet(lte_decode.LOG_PHY_SERING, _phy_body(-80)))
                stop_event.set()
                return True

            st = {}
            with mock.patch.object(lte_watch, "RING", ring_dir), \
                 mock.patch.object(lte_watch, "_run_capture_window", side_effect=fake_run_capture_window):
                lte_watch.capture_loop(-1, st, stop_event=stop_event)

            self.assertEqual(len(observed_cmds), 1)
            dlf_active_arg = observed_cmds[0][observed_cmds[0].index("--dlf-dump") + 1]
            dlf_final_path = dlf_active_arg[:-len(".active")]
            # Active file must be atomically renamed to .dlf after _run_capture_window exits
            self.assertFalse(os.path.exists(dlf_active_arg))
            self.assertTrue(os.path.exists(dlf_final_path))
            # Symlink was not promoted
            self.assertTrue(os.path.islink(symlink_active))

    def test_lte_watch_trim_ring_accounts_for_active_files_and_evicts_finalized_first(self):
        with tempfile.TemporaryDirectory() as td:
            ring_dir = os.path.join(td, "ring")
            os.makedirs(ring_dir, exist_ok=True)
            old_final = os.path.join(ring_dir, "cap_20260101_000001.pcap.dlf")
            cur_active = os.path.join(ring_dir, "cap_20260101_000002.pcap.dlf.active")
            with open(old_final, "wb") as fh:
                fh.write(b"A" * 600)
            with open(cur_active, "wb") as fh:
                fh.write(b"B" * 600)

            st = {}
            with mock.patch.object(lte_watch, "RING", ring_dir), \
                 mock.patch.object(lte_watch, "CAP_BYTES", 800):
                self.assertEqual(lte_watch.ring_bytes(), 1200)
                lte_watch.trim_ring(st)
                # Finalized file evicted first; active file preserved since remaining 600 <= 800
                self.assertFalse(os.path.exists(old_final))
                self.assertTrue(os.path.exists(cur_active))
                self.assertEqual(st["ring_trimmed"], 1)

                # If active file alone exceeds CAP_BYTES, cap is still enforced
                with mock.patch.object(lte_watch, "CAP_BYTES", 400):
                    lte_watch.trim_ring(st)
                self.assertFalse(os.path.exists(cur_active))
                self.assertEqual(st["ring_trimmed"], 2)

    def test_deck_server_ring_files_and_dir_sig_include_active_dlf_but_vault_excludes_it(self):
        with tempfile.TemporaryDirectory() as td:
            ring_dir = os.path.join(td, "ring")
            usb_dir = os.path.join(td, "usb_ring")
            os.makedirs(ring_dir, exist_ok=True)
            os.makedirs(usb_dir, exist_ok=True)

            active_file = os.path.join(ring_dir, "cap_20261231_130000.pcap.dlf.active")
            final_file = os.path.join(ring_dir, "cap_20261231_120000.pcap.dlf")
            with open(final_file, "wb") as fh:
                fh.write(b"1" * 100)
            with open(active_file, "wb") as fh:
                fh.write(b"2" * 250)

            with mock.patch.object(deck_server, "RING_DIR", ring_dir), \
                 mock.patch.object(deck_server, "USB_RING", usb_dir):
                files = deck_server.ring_files()
                names = {f["name"] for f in files}
                self.assertIn("cap_20261231_130000.pcap.dlf.active", names)
                self.assertIn("cap_20261231_120000.pcap.dlf", names)

                sig, _ = deck_server._dir_sig(ring_dir)
                sig_names = {entry[0] for entry in sig}
                self.assertIn("cap_20261231_130000.pcap.dlf.active", sig_names)
                self.assertIn("cap_20261231_120000.pcap.dlf", sig_names)


if __name__ == "__main__":
    unittest.main()
