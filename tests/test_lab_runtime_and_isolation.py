#!/usr/bin/env python3
"""Unit tests for lab/runtime.py, bounded lab storage, flock guards, and path isolation."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lab import (
    acoustic_probe,
    gnss_probe,
    lte_phy_tap,
    modem_ctrl_probe,
    rtl_sdr,
    runtime,
    sensor_probe,
    standalone_diag_probe,
    wifi_motion_lab,
    wifi_phy_probe,
)
from lab.rtl_sdr.capture import RtlCaptureRunner
from lab.sensor_probe.fusion_daemon import LabFusionDaemon


class TestRuntimeHelper(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="lab_runtime_test_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_runtime_dir_default_and_env_override(self) -> None:
        self.assertEqual(
            runtime.lab_runtime_dir("wifi_phy_probe", env={}),
            Path("/data/local/lab/wifi_phy_probe"),
        )
        override = os.path.join(self.tmpdir, "custom_root")
        resolved = runtime.lab_runtime_path(
            "wifi_phy_probe",
            "wifi_phy.db",
            create_parent=True,
            env={runtime.ENV_RUNTIME_ROOT: override},
        )
        self.assertEqual(resolved, Path(override) / "wifi_phy_probe" / "wifi_phy.db")
        self.assertTrue(resolved.parent.is_dir())

        with self.assertRaises(ValueError):
            runtime.lab_runtime_dir("../escape", env={})

    def test_flock_manager_pid_contention_symlink_and_release(self) -> None:
        lock_path = os.path.join(self.tmpdir, "nested", "daemon.lock")
        lock1 = runtime.LabInstanceLock(lock_path)
        res1 = lock1.try_acquire()
        self.assertTrue(res1.acquired)
        self.assertEqual(res1.status, "ACQUIRED")
        self.assertEqual(res1.owner_pid, os.getpid())
        self.assertTrue(lock1.locked)

        with open(lock_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read().strip(), str(os.getpid()))

        # Second lock handle against same file must contend cleanly without blocking
        lock2 = runtime.LabInstanceLock(lock_path)
        res2 = lock2.try_acquire()
        self.assertFalse(res2.acquired)
        self.assertEqual(res2.status, "STANDBY")
        self.assertEqual(res2.reason, runtime.STANDBY_LOCK_CONTENDED)
        self.assertEqual(res2.owner_pid, os.getpid())

        with self.assertRaises(runtime.LockContentionError) as ctx:
            lock2.acquire()
        self.assertEqual(ctx.exception.status, "STANDBY")
        self.assertEqual(ctx.exception.reason, runtime.STANDBY_LOCK_CONTENDED)

        lock1.release()
        self.assertFalse(lock1.locked)

        # After release, acquisition succeeds
        res3 = lock2.try_acquire()
        self.assertTrue(res3.acquired)
        lock2.release()

        # Symlink lockfile must be rejected
        sym_lock = os.path.join(self.tmpdir, "sym.lock")
        os.symlink(lock_path, sym_lock)
        res_sym = runtime.LabInstanceLock(sym_lock).try_acquire()
        self.assertFalse(res_sym.acquired)
        self.assertEqual(res_sym.status, "STANDBY")
        self.assertIn("SYMLINK", res_sym.reason)

    def test_rotating_jsonl_writer_enforces_byte_cap(self) -> None:
        jsonl_path = os.path.join(self.tmpdir, "logs", "stream.jsonl")
        writer = runtime.RotatingJsonlWriter(
            jsonl_path,
            max_file_bytes=512,
            backup_count=2,
        )
        for i in range(60):
            writer.append({"seq": i, "payload": "x" * 64})

        self.assertLessEqual(writer.total_bytes(), 512 * 3)
        self.assertTrue(os.path.exists(jsonl_path))
        self.assertTrue(os.path.exists(f"{jsonl_path}.1"))
        self.assertTrue(os.path.exists(f"{jsonl_path}.2"))
        self.assertFalse(os.path.exists(f"{jsonl_path}.3"))

    def test_sqlite_pruner_clock_guard_batches_and_size_cap(self) -> None:
        db_path = os.path.join(self.tmpdir, "test.db")
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE events (ts REAL, payload TEXT)")

        # Pre-clock-sync guard: skip pruning when now < MIN_SYNCED_EPOCH_S
        conn.executemany(
            "INSERT INTO events VALUES(?, ?)",
            [(10.0, "early1"), (20.0, "early2")],
        )
        conn.commit()
        res_skip = runtime.prune_sqlite_tables(
            conn,
            ["events"],
            now=5000.0,
            retention_s=3600.0,
            db_path=db_path,
        )
        self.assertTrue(res_skip["skipped"])
        self.assertEqual(res_skip["reason"], "clock_unsynced")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 2)

        # Normal retention pruning in bounded batches
        conn.execute("DELETE FROM events")
        now = 1_750_000_000.0
        old_rows = [(now - 9000.0 - i, "o" * 64) for i in range(25)]
        new_rows = [(now - 10.0 + i, "n" * 64) for i in range(5)]
        conn.executemany("INSERT INTO events VALUES(?, ?)", old_rows + new_rows)
        conn.commit()

        res_prune = runtime.prune_sqlite_tables(
            conn,
            ["events"],
            now=now,
            retention_s=3600.0,
            max_db_bytes=10 * 1024 * 1024,
            db_path=db_path,
            batch_size=10,
            max_batches=10,
        )
        self.assertFalse(res_prune["skipped"])
        self.assertEqual(res_prune["deleted"], 25)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 5)

        # Enforce max_db_bytes ceiling by evicting oldest rows and reclaiming pages
        big_rows = [(now + i, "Z" * 2048) for i in range(150)]
        conn.executemany("INSERT INTO events VALUES(?, ?)", big_rows)
        conn.commit()
        before_bytes = runtime.sqlite_db_bytes(db_path)
        self.assertGreater(before_bytes, 65536)

        res_cap = runtime.prune_sqlite_tables(
            conn,
            ["events"],
            now=now + 200,
            retention_s=86400.0,
            max_db_bytes=65536,
            db_path=db_path,
            batch_size=40,
            max_batches=20,
        )
        self.assertGreater(res_cap["size_pruned"], 0)
        self.assertLessEqual(runtime.sqlite_db_bytes(db_path), 65536)
        conn.close()


class TestBoundedWifiPhyAndSensorProbe(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="lab_bounded_test_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_wifi_phy_probe_prunes_all_tables_and_caps_jsonl(self) -> None:
        db_path = os.path.join(self.tmpdir, "wifi_phy.db")
        jsonl_path = os.path.join(self.tmpdir, "wifi_phy.jsonl")
        conn = wifi_phy_probe.init_lab_db(db_path)
        now = 1_750_000_000.0
        old_ts = now - 8 * 86400
        fresh_ts = now - 60

        for ts in (old_ts, old_ts + 1, fresh_ts):
            conn.execute(
                "INSERT INTO probe_cycles VALUES(?,?,?,?,?,?)",
                (ts, "STANDBY", 1.0, 1, "{}", "{}"),
            )
            conn.execute(
                "INSERT INTO signal_poll VALUES(?,?,?,?,?,?,?,?,?)",
                (ts, "STANDBY", None, None, None, None, None, None, "{}"),
            )
            conn.execute(
                "INSERT INTO bss_phy VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ts, "aa:bb:cc:dd:ee:ff", "LabAP", 2412, -60, None, None, None, None, None, None, None, None, "[]"),
            )
        conn.commit()

        res = wifi_phy_probe.prune_lab_db(conn, now=now, retention_s=7 * 86400, db_path=db_path)
        self.assertEqual(res["per_table"]["probe_cycles"], 2)
        self.assertEqual(res["per_table"]["signal_poll"], 2)
        self.assertEqual(res["per_table"]["bss_phy"], 2)
        for tbl in wifi_phy_probe.LAB_DB_TABLES:
            self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0], 1)

        # Optional JSONL output is capped through RotatingJsonlWriter
        writer = runtime.RotatingJsonlWriter(jsonl_path, max_total_bytes=2048, backup_count=1)
        for _ in range(15):
            wifi_phy_probe.probe_once(
                sock_path=os.path.join(self.tmpdir, "absent_sock"),
                db_conn=conn,
                jsonl_writer=writer,
            )
        self.assertLessEqual(writer.total_bytes(), 2048)
        self.assertTrue(os.path.exists(f"{jsonl_path}.1"))
        conn.close()

    def test_sensor_fusion_daemon_rotates_jsonl_under_cap(self) -> None:
        state_file = os.path.join(self.tmpdir, "sensor_state.json")
        jsonl_file = os.path.join(self.tmpdir, "sensor_fusion.jsonl")
        lock_file = os.path.join(self.tmpdir, "sensor_probe.lock")
        cap = 4096

        daemon = LabFusionDaemon(
            sys_root=os.path.join(self.tmpdir, "no_sys"),
            proc_root=os.path.join(self.tmpdir, "no_proc"),
            dev_root=os.path.join(self.tmpdir, "no_dev"),
            state_file=state_file,
            jsonl_file=jsonl_file,
            lock_file=lock_file,
            poll_interval_s=0.01,
            emit_interval_s=0.02,
            jsonl_max_bytes=cap,
            jsonl_backups=1,
        )
        rc = daemon.run(duration_s=0.25, install_signals=False)
        self.assertEqual(rc, 0)
        self.assertLessEqual(daemon.jsonl_writer.total_bytes(), cap)
        self.assertTrue(os.path.exists(jsonl_file))
        self.assertTrue(os.path.exists(f"{jsonl_file}.1"))


class TestDuplicateInstanceStandbyGuards(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="lab_lock_test_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_wifi_phy_probe_duplicate_exits_standby_on_contended_lock(self) -> None:
        lock_path = os.path.join(self.tmpdir, "wifi_phy.lock")
        db_path = os.path.join(self.tmpdir, "wifi_phy.db")
        with runtime.LabInstanceLock(lock_path):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = wifi_phy_probe.main(
                    ["--once", "--db", db_path, "--lockfile", lock_path, "--sock", "/nonexistent"]
                )
            self.assertEqual(rc, 0)
            self.assertIn("STANDBY", buf.getvalue())
            self.assertIn(runtime.STANDBY_LOCK_CONTENDED, buf.getvalue())
            self.assertFalse(os.path.exists(db_path))

    def test_wifi_motion_lab_duplicate_exits_standby_and_summary_still_works(self) -> None:
        lock_path = os.path.join(self.tmpdir, "wifi_motion.lock")
        state_path = os.path.join(self.tmpdir, "wifi_motion_state.json")
        events_path = os.path.join(self.tmpdir, "wifi_motion_events.jsonl")
        with runtime.LabInstanceLock(lock_path):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = wifi_motion_lab.main(
                    [
                        "--max-samples",
                        "1",
                        "--state-file",
                        state_path,
                        "--events-file",
                        events_path,
                        "--lockfile",
                        lock_path,
                        "--sock",
                        "/nonexistent",
                        "--proc-wireless",
                        "/nonexistent",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertIn("STANDBY", buf.getvalue())
            self.assertIn(runtime.STANDBY_LOCK_CONTENDED, buf.getvalue())
            self.assertFalse(os.path.exists(state_path))

            # Read-only --summary must still work while the lock is held
            sum_buf = io.StringIO()
            with contextlib.redirect_stdout(sum_buf):
                sum_rc = wifi_motion_lab.main(
                    ["--summary", "--json", "--state-file", state_path, "--events-file", events_path]
                )
            self.assertEqual(sum_rc, 0)
            summary = json.loads(sum_buf.getvalue())
            self.assertEqual(summary["state"], "STANDBY")

    def test_lte_phy_tap_duplicate_exits_standby_on_contended_lock(self) -> None:
        lock_path = os.path.join(self.tmpdir, "lte_phy_tap.lock")
        out_dir = os.path.join(self.tmpdir, "phy_tap")
        state_path = os.path.join(self.tmpdir, "lte_state.json")
        with runtime.LabInstanceLock(lock_path):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = lte_phy_tap.main(
                    [
                        "--out-dir",
                        out_dir,
                        "--state-file",
                        state_path,
                        "--lockfile",
                        lock_path,
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertIn("STANDBY", buf.getvalue())
            self.assertIn(runtime.STANDBY_LOCK_CONTENDED, buf.getvalue())
            self.assertFalse(os.path.exists(state_path))

    def test_rtl_sdr_capture_duplicate_exits_standby_on_contended_lock(self) -> None:
        out_dir = Path(self.tmpdir) / "rtl_sdr"
        lock_path = out_dir / "rtl_sdr_capture.lock"
        discover_called = False

        def _should_not_run():
            nonlocal discover_called
            discover_called = True
            return [], {}

        with runtime.LabInstanceLock(lock_path):
            runner = RtlCaptureRunner(
                mode="ism433",
                out_dir=out_dir,
                lock_file=lock_path,
                discover_fn=_should_not_run,
            )
            summary = runner.run(once=True)
            self.assertEqual(summary["state"], "STANDBY")
            self.assertEqual(summary["reason"], runtime.STANDBY_LOCK_CONTENDED)
            self.assertEqual(summary["frames_captured"], 0)
            self.assertFalse(discover_called)


class TestLabPathAuditAndDirectExecution(unittest.TestCase):
    def test_all_nine_lab_modules_default_under_data_local_lab(self) -> None:
        audited_paths = {
            "wifi_phy_probe.DEFAULT_DB": wifi_phy_probe.DEFAULT_DB,
            "wifi_phy_probe.DEFAULT_LOCKFILE": wifi_phy_probe.DEFAULT_LOCKFILE,
            "wifi_motion_lab.DEFAULT_STATE_FILE": wifi_motion_lab.DEFAULT_STATE_FILE,
            "wifi_motion_lab.DEFAULT_EVENTS_FILE": wifi_motion_lab.DEFAULT_EVENTS_FILE,
            "wifi_motion_lab.DEFAULT_LOCKFILE": wifi_motion_lab.DEFAULT_LOCKFILE,
            "lte_phy_tap.DEFAULT_OUT_DIR": lte_phy_tap.DEFAULT_OUT_DIR,
            "lte_phy_tap.DEFAULT_STATE_FILE": lte_phy_tap.DEFAULT_STATE_FILE,
            "lte_phy_tap.DEFAULT_LOCKFILE": lte_phy_tap.DEFAULT_LOCKFILE,
            "standalone_diag_probe.DEFAULT_LOCKFILE": standalone_diag_probe.DEFAULT_LOCKFILE,
            "standalone_diag_probe.DEFAULT_REPORT_PATH": standalone_diag_probe.DEFAULT_REPORT_PATH,
            "standalone_diag_probe.DEFAULT_RING_DIR": standalone_diag_probe.DEFAULT_RING_DIR,
            "modem_ctrl_probe.DEFAULT_LOCKFILE": modem_ctrl_probe.DEFAULT_LOCKFILE,
            "modem_ctrl_probe.DEFAULT_REPORT_PATH": modem_ctrl_probe.DEFAULT_REPORT_PATH,
            "sensor_probe.DEFAULT_LAB_DIR": sensor_probe.DEFAULT_LAB_DIR,
            "sensor_probe.DEFAULT_STATE_FILE": sensor_probe.DEFAULT_STATE_FILE,
            "sensor_probe.DEFAULT_JSONL_FILE": sensor_probe.DEFAULT_JSONL_FILE,
            "sensor_probe.DEFAULT_LOCK_FILE": sensor_probe.DEFAULT_LOCK_FILE,
            "gnss_probe.DEFAULT_OUT_DIR": str(gnss_probe.DEFAULT_OUT_DIR),
            "gnss_probe.DEFAULT_LOCK_PATH": str(gnss_probe.DEFAULT_LOCK_PATH),
            "rtl_sdr.DEFAULT_OUT_DIR": str(rtl_sdr.DEFAULT_OUT_DIR),
            "rtl_sdr.DEFAULT_LOCK_FILE": str(rtl_sdr.DEFAULT_LOCK_FILE),
            "acoustic_probe.OUT_PATH": acoustic_probe.OUT_PATH,
        }

        for label, path_val in audited_paths.items():
            self.assertTrue(
                path_val.startswith("/data/local/lab/"),
                f"{label} expected under /data/local/lab/, got {path_val!r}",
            )
            self.assertNotIn("/root/deck/lab", path_val, f"{label} leaked into /root/deck/lab")
            self.assertNotIn("/root/lab", path_val, f"{label} leaked into /root/lab")
            self.assertNotIn("/data/adb/edge-core", path_val, f"{label} leaked into /data/adb/edge-core")

        # Shared hardware ALSA arbitration lock must remain untouched for talk_ptt.py coordination
        self.assertEqual(acoustic_probe.ALSA_LOCK, "/root/deck/alsa_pcm0c8.lock")

    def test_repo_production_trees_isolated_from_lab(self) -> None:
        self.assertFalse(
            (REPO_ROOT / "deck" / "lab").exists(),
            "deck/lab must not exist; all lab spikes must live under top-level lab/",
        )
        forbidden_tokens = (
            "deck/lab",
            "deck.lab",
            "lab/",
            "wifi_motion_lab",
            "DECK_ENABLE_WIFI_MOTION_LAB",
        )
        text_suffixes = {".py", ".sh", ".html", ".js", ".md", ".rc", ".template", ".txt", ".json"}
        for prod_dir_name in ("deck", "boot"):
            prod_dir = REPO_ROOT / prod_dir_name
            for path in sorted(prod_dir.rglob("*")):
                if not path.is_file() or path.suffix not in text_suffixes:
                    continue
                try:
                    content = path.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    continue
                for token in forbidden_tokens:
                    self.assertNotIn(
                        token,
                        content,
                        f"Production file {path.relative_to(REPO_ROOT)} references forbidden lab token {token!r}",
                    )

    def test_direct_script_execution_chroot_style(self) -> None:
        scripts = [
            REPO_ROOT / "lab" / "wifi_phy_probe.py",
            REPO_ROOT / "lab" / "wifi_motion_lab.py",
            REPO_ROOT / "lab" / "lte_phy_tap.py",
            REPO_ROOT / "lab" / "standalone_diag_probe.py",
            REPO_ROOT / "lab" / "acoustic_probe.py",
            REPO_ROOT / "lab" / "sensor_probe" / "fusion_daemon.py",
            REPO_ROOT / "lab" / "rtl_sdr" / "capture.py",
        ]
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        for script in scripts:
            proc = subprocess.run(
                [sys.executable, str(script), "--help"],
                capture_output=True,
                text=True,
                timeout=15,
                env=env,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Direct execution failed for {script}: {proc.stderr}",
            )


if __name__ == "__main__":
    unittest.main()
