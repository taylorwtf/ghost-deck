#!/usr/bin/env python3
"""Reliability tests for shared SQLite helper, WAL enforcement, schema migration,
atomic lte_decode batches, rf_watchdog deadlock prevention, and FD-leak freedom."""

import ast
import concurrent.futures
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
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import db_util  # noqa: E402
import deck_server  # noqa: E402
import gnss_log  # noqa: E402
import lte_decode  # noqa: E402
import modem_log  # noqa: E402
import rf_collector  # noqa: E402
import rf_watchdog  # noqa: E402


def _count_db_fds(db_path):
    """Count open file descriptors in current process referencing db_path (incl. -wal/-shm)."""
    abs_db = os.path.abspath(db_path)
    fd_dir = "/proc/self/fd"
    count = 0
    for name in os.listdir(fd_dir):
        try:
            target = os.readlink(os.path.join(fd_dir, name))
            if target.startswith(abs_db):
                count += 1
        except OSError:
            continue
    return count


def _make_dlf_bytes():
    """Build minimal valid DLF payload with one 0xB112 PHY RSSI record and one 0xB0C0 RRC-OTA record."""
    # 1) LOG_PHY_SERING (0xB112): 12-byte header + >=18-byte body with RSSI=-85 (0xAB) at offset 17
    phy_body = bytearray(24)
    phy_body[lte_decode.PHY_RSSI_OFF] = (-85) & 0xFF
    phy_hdr = struct.pack("<HHQ", 12 + len(phy_body), lte_decode.LOG_PHY_SERING, 0)

    # 2) LOG_RRC_OTA (0xB0C0): parse_ext expects ev<8 (6B: ev,rrc_rel,rrc_ver,bearer,phy)
    #    followed by <HHBH (freq, sfn, chtype, ln) where ln == len(msg) and len(payload) >= off+hsz+2
    msg = b"\x00\x00"
    ext = struct.pack("<BBBBH", 1, 10, 0, 0, 123) + struct.pack("<HHBH", 2100, 100, 0x2e, len(msg)) + msg
    rrc_hdr = struct.pack("<HHQ", 12 + len(ext), lte_decode.LOG_RRC_OTA, 0)
    return phy_hdr + bytes(phy_body) + rrc_hdr + ext


class TestStaticAudit(unittest.TestCase):
    """Verify 100% of SQLite connection sites in deck/ go through db_util with hardened rules."""

    def test_no_direct_sqlite3_connect_outside_db_util(self):
        direct_calls = []
        for root, dirs, files in os.walk(DECK_DIR):
            # Exclude vendored upstream qcsuper
            rel_root = os.path.relpath(root, DECK_DIR)
            if rel_root.startswith(os.path.join("lte", "qcsuper")):
                continue
            for fn in sorted(files):
                if not fn.endswith(".py"):
                    continue
                full = os.path.join(root, fn)
                rel = os.path.relpath(full, REPO_ROOT)
                with open(full, "r", encoding="utf-8") as fh:
                    tree = ast.parse(fh.read(), filename=rel)
                for node in ast.walk(tree):
                    if isinstance(node, ast.Call):
                        func = node.func
                        if (
                            isinstance(func, ast.Attribute)
                            and func.attr == "connect"
                            and isinstance(func.value, ast.Name)
                            and func.value.id == "sqlite3"
                        ):
                            direct_calls.append((rel, node.lineno))
        non_util = [(p, ln) for p, ln in direct_calls if p != "deck/db_util.py"]
        self.assertEqual(non_util, [], f"Direct sqlite3.connect() outside db_util.py: {non_util}")
        self.assertGreaterEqual(len(direct_calls), 2)

    def test_deck_server_all_s2_db_and_wr_db_calls_use_with(self):
        srv_path = os.path.join(DECK_DIR, "deck_server.py")
        with open(srv_path, "r", encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), filename=srv_path)

        # Build parent map
        parent_map = {}
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                parent_map[child] = parent

        call_sites = []
        unwrapped = []
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in ("s2_db", "wr_db")
            ):
                call_sites.append((node.func.id, node.lineno))
                p = parent_map.get(node)
                if not isinstance(p, ast.withitem):
                    unwrapped.append((node.func.id, node.lineno))

        self.assertEqual(len(call_sites), 20, f"Expected 20 s2_db/wr_db call sites, found {len(call_sites)}")
        self.assertEqual(unwrapped, [], f"s2_db/wr_db calls not in with-blocks: {unwrapped}")


class TestSchemaMigration(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_mig_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")

    def test_dedup_and_primary_key_and_indexes_and_idempotency(self):
        # Create legacy DB without PRIMARY KEY on watch/notes and with duplicate rows
        c = sqlite3.connect(self.db_path)
        c.executescript(
            """
            CREATE TABLE wifi(bssid TEXT,ssid TEXT,chan INTEGER,mhz INTEGER,rssi INTEGER,
              cipher TEXT,vendor TEXT,first REAL,last REAL,PRIMARY KEY(bssid));
            CREATE TABLE events(ts REAL,src TEXT,kind TEXT,data TEXT);
            CREATE TABLE cells(ts REAL,sim TEXT,data TEXT);
            CREATE TABLE rssi_hist(key TEXT,ts REAL,v REAL);
            CREATE TABLE watch(key TEXT,ts REAL);
            CREATE TABLE notes(key TEXT,txt TEXT);
            CREATE TABLE gnss(ts REAL,lat REAL,lon REAL,alt REAL,sats INTEGER,cn0 REAL);
            INSERT INTO notes VALUES ('w:aa:bb', 'old note');
            INSERT INTO notes VALUES ('w:aa:bb', 'newer note');
            INSERT INTO notes VALUES ('w:cc:dd', 'solo note');
            INSERT INTO watch VALUES ('w:aa:bb', 100.0);
            INSERT INTO watch VALUES ('w:aa:bb', 200.0);
            INSERT INTO watch VALUES ('w:ee:ff', 150.0);
            """
        )
        c.commit()
        c.close()

        db_util.ensure_schema(self.db_path)

        with db_util.read_conn(self.db_path) as r:
            self.assertEqual(r.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            self.assertEqual(r.execute("PRAGMA user_version").fetchone()[0], db_util.SCHEMA_VERSION)

            # Verify PRIMARY KEY on watch and notes
            watch_pk = [row for row in r.execute("PRAGMA table_info(watch)") if row[1] == "key" and row[5] == 1]
            notes_pk = [row for row in r.execute("PRAGMA table_info(notes)") if row[1] == "key" and row[5] == 1]
            self.assertEqual(len(watch_pk), 1)
            self.assertEqual(len(notes_pk), 1)

            # Verify deduplication kept highest rowid
            notes_rows = dict(r.execute("SELECT key, txt FROM notes").fetchall())
            self.assertEqual(notes_rows, {"w:aa:bb": "newer note", "w:cc:dd": "solo note"})
            watch_rows = dict(r.execute("SELECT key, ts FROM watch").fetchall())
            self.assertEqual(watch_rows, {"w:aa:bb": 200.0, "w:ee:ff": 150.0})

            # Verify all 7 ts indexes exist
            idxs = {
                row[0]
                for row in r.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
            }
            for expected in (
                "idx_rssi_hist_key_ts",
                "idx_events_ts",
                "idx_cells_ts",
                "idx_phy_ts",
                "idx_sib1_ts",
                "idx_mib_ts",
                "idx_gnss_ts",
            ):
                self.assertIn(expected, idxs)

        # Verify idempotency and concurrent boot safety
        errors = []

        def worker():
            try:
                db_util.ensure_schema(self.db_path)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])


class TestNoteSetWatchAndConcurrency(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_srv_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        # Start with a legacy DB (no PK on watch/notes) to verify migration on first write
        c = sqlite3.connect(self.db_path)
        c.executescript(
            """
            CREATE TABLE wifi(bssid TEXT,ssid TEXT,chan INTEGER,mhz INTEGER,rssi INTEGER,
              cipher TEXT,vendor TEXT,first REAL,last REAL,PRIMARY KEY(bssid));
            CREATE TABLE events(ts REAL,src TEXT,kind TEXT,data TEXT);
            CREATE TABLE cells(ts REAL,sim TEXT,data TEXT);
            CREATE TABLE rssi_hist(key TEXT,ts REAL,v REAL);
            CREATE TABLE watch(key TEXT,ts REAL);
            CREATE TABLE notes(key TEXT,txt TEXT);
            CREATE TABLE gnss(ts REAL,lat REAL,lon REAL,alt REAL,sats INTEGER,cn0 REAL);
            INSERT INTO wifi VALUES('aa:bb:cc:dd:ee:ff','TestNet',6,2437,-60,'WPA2','Vendor',1000,2000);
            INSERT INTO rssi_hist VALUES('w:aa:bb:cc:dd:ee:ff', 1900, -60);
            """
        )
        c.commit()
        c.close()

        self.token = "test-reliability-token-abcdef0123456789"
        self.token_file = os.path.join(self.tmpdir, "deck_token")
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")

        self._orig = {
            "RFDB": deck_server.RFDB,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "DECK_TOKEN_FILE": deck_server.DECK_TOKEN_FILE,
        }
        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = self.token
        deck_server.DECK_TOKEN_FILE = self.token_file

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        for k, v in self._orig.items():
            setattr(deck_server, k, v)

    def _req(self, method, path, body=None):
        headers = {"Authorization": f"Bearer {self.token}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Origin"] = self.base_url
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_note_set_and_watch_add_keep_single_latest_row(self):
        key = "w:aa:bb:cc:dd:ee:ff"
        st1, r1 = self._req("POST", "/api/action", {"action": "note_set", "key": key, "txt": "old note"})
        self.assertEqual(st1, 200)
        self.assertTrue(r1["ok"])

        st2, r2 = self._req("POST", "/api/action", {"action": "note_set", "key": key, "txt": "updated note"})
        self.assertEqual(st2, 200)
        self.assertTrue(r2["ok"])

        st3, r3 = self._req("POST", "/api/action", {"action": "watch_add", "key": key})
        self.assertEqual(st3, 200)
        self.assertTrue(r3["ok"])
        st4, r4 = self._req("POST", "/api/action", {"action": "watch_add", "key": key})
        self.assertEqual(st4, 200)
        self.assertTrue(r4["ok"])

        stc, contact = self._req("GET", f"/api/contact?key={key}")
        self.assertEqual(stc, 200)
        self.assertEqual(contact["note"], "updated note")
        self.assertTrue(contact["watch"])

        with db_util.read_conn(self.db_path) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM notes WHERE key=?", (key,)).fetchone()[0], 1)
            self.assertEqual(c.execute("SELECT txt FROM notes WHERE key=?", (key,)).fetchone()[0], "updated note")
            self.assertEqual(c.execute("SELECT COUNT(*) FROM watch WHERE key=?", (key,)).fetchone()[0], 1)

    def test_100_concurrent_requests_no_fd_leak_and_clean_checkpoint(self):
        db_util.ensure_schema(self.db_path)
        baseline_fds = _count_db_fds(self.db_path)

        paths = [
            "/api/meta",
            "/api/contact?key=w:aa:bb:cc:dd:ee:ff",
            "/api/hists",
            "/api/stage2",
            "/api/hist",
            "/api/atlas",
            "/api/heat",
            "/api/insights",
            "/api/field",
            "/api/lte_truth",
            "/api/vault",
        ]

        def fetch(i):
            path = paths[i % len(paths)]
            status, _ = self._req("GET", path)
            return status

        with concurrent.futures.ThreadPoolExecutor(max_workers=20) as pool:
            results = list(pool.map(fetch, range(100)))

        self.assertEqual(results, [200] * 100)
        after_fds = _count_db_fds(self.db_path)
        self.assertEqual(after_fds, baseline_fds, f"FD leak detected: baseline={baseline_fds}, after={after_fds}")

        # Write a row so WAL has frames, then checkpoint(TRUNCATE) with zero pinned readers
        with db_util.write_tx(self.db_path) as c:
            c.execute("INSERT INTO events VALUES(?,?,?,?)", (time.time(), "test", "PING", "ok"))
        busy, log_frames, ckpt = db_util.wal_checkpoint(self.db_path, mode="TRUNCATE")
        self.assertEqual(busy, 0, f"Pinned WAL readers prevented checkpoint: busy={busy}")
        wal_file = self.db_path + "-wal"
        if os.path.exists(wal_file):
            self.assertEqual(os.path.getsize(wal_file), 0)


class TestLteDecodeAtomicRetry(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_lte_")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(self.ring_dir, exist_ok=True)
        self.dlf_path = os.path.join(self.ring_dir, "cap_001.dlf")
        with open(self.dlf_path, "wb") as fh:
            fh.write(_make_dlf_bytes())

        self.db_path = os.path.join(self.tmpdir, "rf.db")
        db_util.ensure_schema(self.db_path)

        self.state_f = os.path.join(self.tmpdir, "decode_state.json")
        self.cells_f = os.path.join(self.tmpdir, "decoded_cells.json")
        self.phy_f = os.path.join(self.tmpdir, "phy_rssi.json")
        self.mib_f = os.path.join(self.tmpdir, "mib_obs.json")
        self.page_f = os.path.join(self.tmpdir, "paging_obs.json")
        self.lte_state = os.path.join(self.tmpdir, "lte_state.json")

        self._orig = {
            "RING": lte_decode.RING,
            "RFDB": lte_decode.RFDB,
            "STATE_F": lte_decode.STATE_F,
            "CELLS_F": lte_decode.CELLS_F,
            "PHY_F": lte_decode.PHY_F,
            "MIB_F": lte_decode.MIB_F,
            "PAGE_F": lte_decode.PAGE_F,
            "LTE_STATE": lte_decode.LTE_STATE,
            "DEFAULT_TIMEOUT": db_util.DEFAULT_TIMEOUT,
        }
        lte_decode.RING = self.ring_dir
        lte_decode.RFDB = self.db_path
        lte_decode.STATE_F = self.state_f
        lte_decode.CELLS_F = self.cells_f
        lte_decode.PHY_F = self.phy_f
        lte_decode.MIB_F = self.mib_f
        lte_decode.PAGE_F = self.page_f
        lte_decode.LTE_STATE = self.lte_state

    def tearDown(self):
        for k, v in self._orig.items():
            if k == "DEFAULT_TIMEOUT":
                db_util.DEFAULT_TIMEOUT = v
            else:
                setattr(lte_decode, k, v)

    def test_locked_db_keeps_offsets_unchanged_and_replays_on_next_run(self):
        # Seed initial state with offset 0
        with open(self.state_f, "w") as fh:
            json.dump({"offsets": {}}, fh)

        # Hold an exclusive write lock on rf.db
        locker = sqlite3.connect(self.db_path, isolation_level=None)
        locker.execute("BEGIN IMMEDIATE")
        try:
            # Make busy timeout short for this test so it fails quickly
            db_util.DEFAULT_TIMEOUT = 0.2
            err_buf = io.StringIO()
            out_buf = io.StringIO()
            with redirect_stderr(err_buf), redirect_stdout(out_buf):
                lte_decode.decode_once()
            self.assertIn("locked", err_buf.getvalue().lower())

            # Offsets on disk MUST remain unchanged
            with open(self.state_f) as fh:
                st_after_fail = json.load(fh)
            self.assertEqual(st_after_fail.get("offsets"), {})
        finally:
            locker.execute("ROLLBACK")
            locker.close()
            db_util.DEFAULT_TIMEOUT = self._orig["DEFAULT_TIMEOUT"]

        # Confirm nothing was written to DB on failed run
        with db_util.read_conn(self.db_path) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM phy").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM cells").fetchone()[0], 0)

        # Now run decode_once() again with lock released -> replays and persists batch
        err_buf = io.StringIO()
        out_buf = io.StringIO()
        with redirect_stderr(err_buf), redirect_stdout(out_buf):
            lte_decode.decode_once()
        self.assertEqual(err_buf.getvalue(), "")

        with open(self.state_f) as fh:
            st_after_ok = json.load(fh)
        self.assertEqual(st_after_ok["offsets"].get("cap_001.dlf"), os.path.getsize(self.dlf_path))

        with db_util.read_conn(self.db_path) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM phy").fetchone()[0], 1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM cells").fetchone()[0], 1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM ring_manifest").fetchone()[0], 1)


class TestRfWatchdogNoDeadlock(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_wd_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        db_util.ensure_schema(self.db_path)

        with db_util.write_tx(self.db_path) as c:
            c.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("11:22:33:44:55:66", "OfficeWiFi", 6, 2437, -55, "WPA2", "Vendor", 1000.0, 2000.0),
            )

        self.mib_obs = os.path.join(self.tmpdir, "mib_obs.json")
        with open(self.mib_obs, "w") as fh:
            json.dump(
                {"last": {"dl_bw": "n100", "phich": "one", "part_earfcn": "2100"}},
                fh,
            )

        self._orig = {
            "DB": rf_watchdog.DB,
            "STATE": rf_watchdog.STATE,
            "LTE_STATE": rf_watchdog.LTE_STATE,
            "MIB_OBS": rf_watchdog.MIB_OBS,
            "PAGING_OBS": rf_watchdog.PAGING_OBS,
        }
        rf_watchdog.DB = self.db_path
        rf_watchdog.STATE = os.path.join(self.tmpdir, "deck_state.json")
        rf_watchdog.LTE_STATE = os.path.join(self.tmpdir, "lte_state.json")
        rf_watchdog.MIB_OBS = self.mib_obs
        rf_watchdog.PAGING_OBS = os.path.join(self.tmpdir, "paging_obs.json")

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(rf_watchdog, k, v)

    def test_new_bssid_and_cell_reconfig_commit_without_deadlock(self):
        base = {
            "bssids": {},
            "ssid_bss": {},
            "mib": {"dl_bw": "n50", "phich": "half", "part_earfcn": "1800"},
        }
        alerts = []
        rf_watchdog.run_cycle(base, alerts, db_path=self.db_path)

        with db_util.read_conn(self.db_path) as c:
            kinds = [r[0] for r in c.execute("SELECT kind FROM events ORDER BY rowid").fetchall()]
        self.assertIn("NEW_BSSID", kinds)
        self.assertIn("CELL_RECONFIG", kinds)


class TestCollectorCheckpointAndLoggers(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_misc_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        db_util.ensure_schema(self.db_path)
        self._orig_gnss = gnss_log.RFDB
        self._orig_modem = modem_log.RFDB
        gnss_log.RFDB = self.db_path
        modem_log.RFDB = self.db_path

    def tearDown(self):
        gnss_log.RFDB = self._orig_gnss
        modem_log.RFDB = self._orig_modem

    def test_gnss_and_modem_helpers_use_db_util_and_close_fds(self):
        base_fds = _count_db_fds(self.db_path)
        self.assertTrue(gnss_log.db_insert_fix(time.time(), {"lat": 37.0, "lon": -122.0, "alt_m": 10.0}))
        modem_log.evts_insert("modem_cell_new", {"pci": 10, "earfcn": 2100})
        latest = modem_log.db_latest()
        self.assertIsInstance(latest, dict)
        self.assertEqual(_count_db_fds(self.db_path), base_fds)

    def test_collector_maybe_checkpoint_and_busy_logging(self):
        # Not due yet -> returns unchanged timestamp
        t0 = 1000.0
        self.assertEqual(rf_collector.maybe_checkpoint(t0, now=t0 + 100, db_path=self.db_path), t0)

        # Write a frame to WAL, then hold a read snapshot to force busy=1 during TRUNCATE
        with db_util.write_tx(self.db_path) as c:
            c.execute("INSERT INTO events VALUES(?,?,?,?)", (time.time(), "test", "EV", "1"))

        reader = sqlite3.connect(self.db_path)
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM events").fetchone()
        try:
            with db_util.write_tx(self.db_path) as c:
                c.execute("INSERT INTO events VALUES(?,?,?,?)", (time.time(), "test", "EV", "2"))
            buf = io.StringIO()
            with redirect_stdout(buf):
                t1 = rf_collector.maybe_checkpoint(
                    t0, now=t0 + rf_collector.CHECKPOINT_INTERVAL_S + 1, db_path=self.db_path
                )
            self.assertEqual(t1, t0 + rf_collector.CHECKPOINT_INTERVAL_S + 1)
            self.assertIn("wal_checkpoint(TRUNCATE) busy=1", buf.getvalue())
        finally:
            reader.close()

        # Once reader closes, checkpoint succeeds cleanly with busy=0
        busy, _log, _ckpt = db_util.wal_checkpoint(self.db_path, mode="TRUNCATE")
        self.assertEqual(busy, 0)


if __name__ == "__main__":
    unittest.main()
