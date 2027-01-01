"""Unit tests for the isolated vault_sentinel lab spike (deck/lab/vault_sentinel/)."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab.vault_sentinel import (
    CURATED_TRACEPOINTS,
    ENV_OPT_IN,
    STATE_DEGRADED_LEDGER_CORRUPT,
    STATE_LIVE_SENTINEL,
    STATE_LIVE_VAULT_SEALED,
    STATE_PREFLIGHT_DEGRADED,
    STATE_PREFLIGHT_READY,
    STATE_STANDBY_LOCK_CONTENTION,
    STATE_STANDBY_NO_DEBUGFS,
    STATE_STANDBY_NO_HWRNG,
    STATE_STANDBY_OPT_IN_DISABLED,
)
from deck.lab.vault_sentinel.gates import (
    evaluate_all_gates,
    evaluate_gate_1,
    evaluate_gate_2,
    evaluate_gate_3,
)
from deck.lab.vault_sentinel.io_utils import (
    PROTECTED_OUT_FILES,
    acquire_exclusive_lock,
    append_bounded_jsonl,
    append_jsonl_durable,
    copy_regular_file_bounded,
    enforce_out_cap,
    open_regular_readonly,
    release_exclusive_lock,
    write_json_atomic,
    write_jsonl_durable_new,
)
from deck.lab.vault_sentinel.probe import run_capability_preflight, run_probe
from deck.lab.vault_sentinel.sentinel import (
    MAX_PARTIAL_LINE_BYTES,
    MIN_SCORE_WINDOW_RATIO,
    RollingRateDetector,
    TracepointSentinel,
    collect_cpufreq_snapshot,
    collect_devfreq_snapshot,
    parse_trace_event_counts,
    probe_debugfs_tracing,
)
from deck.lab.vault_sentinel.vault_ledger import (
    CHECKPOINT_ROW_TYPE,
    HwrngUnavailableError,
    LedgerCorruptionError,
    _recover_incomplete_rollover,
    _rollover_staging_path,
    _validate_staged_checkpoint,
    anchor_or_load_signing_key,
    compute_chain_hash,
    compute_entry_signature,
    discover_ledger_epochs,
    discover_ledger_epochs_strict,
    export_ledger_to_jsonl,
    hash_confined_ring_file,
    migrate_jsonl_to_sqlite,
    read_hwrng_bytes,
    seal_ring_manifest,
    sqlite_sidecar_paths,
    validate_sqlite_ledger_files,
)
from deck.lab.vault_sentinel.verify import (
    CORE_FIELDS,
    run_tamper_detection_check,
    verify_ledger_and_files,
)


def _create_rfdb_with_segments(
    rfdb_path: Path,
    ring_dir: Path,
    count: int = 5,
) -> list[tuple[str, Path, str]]:
    """Create ``count`` real ring files and matching ``ring_manifest`` rows."""
    ring_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(rfdb_path))
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS ring_manifest"
            "(path TEXT PRIMARY KEY, size INTEGER, sha TEXT, ts REAL)"
        )
        created = []
        base_ts = 1760000000.0
        for idx in range(1, count + 1):
            fname = f"seg_{idx:03d}.dlf"
            payload = f"REAL-RF-RING-SEGMENT-{idx:03d}-PAYLOAD-".encode("ascii") * 64
            fpath = ring_dir / fname
            fpath.write_bytes(payload)
            digest = hashlib.sha256(payload).hexdigest()
            conn.execute(
                "INSERT OR REPLACE INTO ring_manifest VALUES(?,?,?,?)",
                (fname, len(payload), digest, base_ts + idx),
            )
            created.append((fname, fpath, digest))
        conn.commit()
    finally:
        conn.close()
    return created


def _create_fake_hwrng(path: Path, size: int = 4096) -> Path:
    """Create a deterministic non-symlink entropy source file for local testing."""
    data = bytes(((i * 73 + 19) % 256) for i in range(size))
    path.write_bytes(data)
    return path


def _create_fake_tracing_dir(
    root: Path, include_trace_pipe: bool = False
) -> Path:
    """Create a simulated debugfs tracing tree with curated tracepoints."""
    tracing = root / "tracing"
    events = tracing / "events"
    for subsys, ev_names in CURATED_TRACEPOINTS.items():
        for ev in ev_names:
            ev_dir = events / subsys / ev
            ev_dir.mkdir(parents=True, exist_ok=True)
            (ev_dir / "enable").write_text("0\n", encoding="ascii")
    (tracing / "trace").write_text("# tracer: nop\n", encoding="ascii")
    if include_trace_pipe:
        os.mkfifo(tracing / "trace_pipe")
    return tracing


def _create_fake_sysfs(sys_root: Path) -> Path:
    """Create simulated cpufreq and devfreq sysfs entries."""
    cpu0 = sys_root / "devices" / "system" / "cpu" / "cpu0" / "cpufreq"
    cpu0.mkdir(parents=True, exist_ok=True)
    (cpu0 / "scaling_cur_freq").write_text("1804800\n", encoding="ascii")
    (cpu0 / "scaling_governor").write_text("interactive\n", encoding="ascii")

    df = sys_root / "class" / "devfreq" / "1c00000.qcom,kgsl-3d0"
    df.mkdir(parents=True, exist_ok=True)
    (df / "cur_freq").write_text("400000000\n", encoding="ascii")
    (df / "min_freq").write_text("133000000\n", encoding="ascii")
    (df / "max_freq").write_text("650000000\n", encoding="ascii")
    (df / "governor").write_text("msm-adreno-tz\n", encoding="ascii")
    return sys_root


class TestVaultSentinelOptInAndGuards(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="vault_sentinel_test_")
        self.root = Path(self.tmp.name)
        self.out_dir = self.root / "out"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_opt_in_disabled_exits_zero_with_standby_and_zero_synthetic(self) -> None:
        code, report = run_probe(out_dir=self.out_dir, env={})
        self.assertEqual(code, 0)
        self.assertEqual(report["state"], STATE_STANDBY_OPT_IN_DISABLED)
        self.assertEqual(report["synthetic_records"], 0)
        self.assertIsNone(report["preflight"])
        status = json.loads((self.out_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["state"], STATE_STANDBY_OPT_IN_DISABLED)
        self.assertEqual(status["synthetic_records"], 0)

    def test_cli_without_opt_in_exits_zero(self) -> None:
        env = dict(os.environ)
        env.pop(ENV_OPT_IN, None)
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "deck" / "lab" / "vault_sentinel" / "probe.py"),
                "--out-dir",
                str(self.out_dir),
                "--json",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["state"], STATE_STANDBY_OPT_IN_DISABLED)
        self.assertEqual(payload["synthetic_records"], 0)

    def test_lock_contention_returns_standby_lock_contention(self) -> None:
        lock_path = self.out_dir / "vault_sentinel.lock"
        fd = acquire_exclusive_lock(lock_path)
        self.assertIsNotNone(fd)
        try:
            code, report = run_probe(
                out_dir=self.out_dir,
                env={ENV_OPT_IN: "1"},
                lock_path=lock_path,
            )
            self.assertEqual(code, 0)
            self.assertEqual(report["state"], STATE_STANDBY_LOCK_CONTENTION)
            self.assertEqual(report["synthetic_records"], 0)
        finally:
            release_exclusive_lock(fd)

    def test_preflight_degrades_cleanly_when_interfaces_absent(self) -> None:
        pre = run_capability_preflight(
            hwrng_path=self.root / "no_hwrng",
            tracing_dir=self.root / "no_tracing",
            proc_mounts_path=self.root / "no_mounts",
            rfdb_path=self.root / "no_rf.db",
            ring_dirs=(self.root / "no_ring",),
            sys_root=self.root / "no_sys",
        )
        self.assertEqual(pre["hwrng"]["state"], STATE_STANDBY_NO_HWRNG)
        self.assertFalse(pre["hwrng"]["live_read_ok"])
        self.assertEqual(pre["debugfs"]["state"], STATE_STANDBY_NO_DEBUGFS)
        self.assertFalse(pre["ring_manifest"]["accessible"])
        self.assertEqual(pre["synthetic_records"], 0)

    def test_preflight_ready_when_all_interfaces_available(self) -> None:
        hwrng = _create_fake_hwrng(self.root / "hwrng")
        tracing = _create_fake_tracing_dir(self.root, include_trace_pipe=True)
        sys_root = _create_fake_sysfs(self.root / "sys")
        ring_dir = self.root / "ring"
        rfdb = self.root / "rf.db"
        _create_rfdb_with_segments(rfdb, ring_dir, count=2)
        mounts = self.root / "mounts"
        mounts.write_text(
            "debugfs /sys/kernel/debug debugfs rw,relatime 0 0\n",
            encoding="ascii",
        )

        pre = run_capability_preflight(
            hwrng_path=hwrng,
            tracing_dir=tracing,
            proc_mounts_path=mounts,
            rfdb_path=rfdb,
            ring_dirs=(ring_dir,),
            sys_root=sys_root,
        )
        self.assertEqual(pre["state"], STATE_PREFLIGHT_READY)
        self.assertTrue(pre["hwrng"]["live_read_ok"])
        self.assertEqual(pre["debugfs"]["state"], "DEBUGFS_READY")
        self.assertTrue(pre["debugfs"]["mounts"]["debugfs_mounted"])
        self.assertTrue(pre["ring_manifest"]["accessible"])
        self.assertEqual(pre["ring_manifest"]["ring_manifest_rows"], 2)
        self.assertTrue(pre["cpufreq"]["available"])
        self.assertTrue(pre["devfreq"]["available"])


class TestSignedVaultLedgerAndVerification(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="vault_ledger_test_")
        self.root = Path(self.tmp.name)
        self.out_dir = self.root / "out"
        self.ring_dir = self.root / "ring"
        self.rfdb = self.root / "rf.db"
        self.hwrng = _create_fake_hwrng(self.root / "hwrng")
        self.segments = _create_rfdb_with_segments(self.rfdb, self.ring_dir, count=5)
        self.usb_eviction_key_path = self.root / "usb_pull_token"
        self.usb_eviction_key_path.write_text(
            "test-vault-ledger-eviction-secret-0123456789abcdef\n",
            encoding="utf-8",
        )
        os.chmod(self.usb_eviction_key_path, 0o600)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_seal_five_segments_and_verify_offline(self) -> None:
        res = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(res["state"], STATE_LIVE_VAULT_SEALED)
        self.assertEqual(res["sealed_new"], 5)
        self.assertEqual(res["total_sealed"], 5)
        self.assertEqual(res["synthetic_records"], 0)

        # Key file must be owner-only (0o600)
        key_mode = os.stat(self.out_dir / "vault_key.json").st_mode & 0o777
        self.assertEqual(key_mode, 0o600)

        # Idempotent re-seal adds 0 duplicates
        res2 = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(res2["sealed_new"], 0)
        self.assertEqual(res2["total_sealed"], 5)

        ver = verify_ledger_and_files(
            ledger_path=self.out_dir / "vault_ledger.db",
            key_path=self.out_dir / "vault_key.json",
            ring_dirs=(self.ring_dir,),
        )
        self.assertTrue(ver["passed"], ver)
        self.assertEqual(ver["verified_count"], 5)
        self.assertEqual(ver["errors"], [])

    def test_one_byte_ring_file_tamper_fails_immediately(self) -> None:
        seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        # Flip 1 byte in segment 3
        _fname, fpath, _digest = self.segments[2]
        raw = bytearray(fpath.read_bytes())
        raw[10] ^= 0x01
        fpath.write_bytes(bytes(raw))

        ver = verify_ledger_and_files(
            ledger_path=self.out_dir / "vault_ledger.db",
            key_path=self.out_dir / "vault_key.json",
            ring_dirs=(self.ring_dir,),
        )
        self.assertFalse(ver["passed"])
        errs = [e["err"] for e in ver["errors"]]
        self.assertIn("file_sha_mismatch", errs)

    def test_one_byte_ledger_row_tamper_fails_immediately(self) -> None:
        seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        ledger_path = self.out_dir / "vault_ledger.db"
        conn = sqlite3.connect(str(ledger_path))
        try:
            nonce = conn.execute(
                "SELECT hwrng_nonce FROM ledger_rows WHERE seq = 2"
            ).fetchone()[0]
            tampered_nonce = ("a" if nonce[0] != "a" else "b") + nonce[1:]
            conn.execute(
                "UPDATE ledger_rows SET hwrng_nonce = ? WHERE seq = 2",
                (tampered_nonce,),
            )
            conn.commit()
        finally:
            conn.close()

        ver = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=self.out_dir / "vault_key.json",
            ring_dirs=(self.ring_dir,),
        )
        self.assertFalse(ver["passed"])
        errs = [e["err"] for e in ver["errors"]]
        self.assertIn("chain_hash_mismatch", errs)
        self.assertIn("signature_mismatch", errs)

    def test_non_destructive_tamper_self_check_passes(self) -> None:
        seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        report = run_tamper_detection_check(
            ledger_path=self.out_dir / "vault_ledger.db",
            key_path=self.out_dir / "vault_key.json",
            ring_dirs=(self.ring_dir,),
            out_dir=self.out_dir,
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertTrue(report["passed"], report)
        self.assertTrue(report["file_tamper_detected"])
        self.assertTrue(report["ledger_tamper_detected"])
        self.assertTrue(report["eviction_tamper_detected"])
        self.assertTrue(report["eviction_key_trusted"])
        self.assertIsNone(report["eviction_key_error"])
        self.assertIn(
            "eviction_sig_invalid",
            [e["err"] for e in report["eviction_tamper_errors"]],
        )
        # Confirm original archive is still intact
        ver = verify_ledger_and_files(
            ledger_path=self.out_dir / "vault_ledger.db",
            key_path=self.out_dir / "vault_key.json",
            ring_dirs=(self.ring_dir,),
        )
        self.assertTrue(ver["passed"])

    def test_missing_hwrng_returns_standby_zero_synthetic(self) -> None:
        res = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.root / "missing_hwrng",
        )
        self.assertEqual(res["state"], STATE_STANDBY_NO_HWRNG)
        self.assertEqual(res["sealed_new"], 0)
        self.assertEqual(res["synthetic_records"], 0)
        self.assertFalse((self.out_dir / "vault_key.json").exists())
        self.assertFalse((self.out_dir / "vault_ledger.db").exists())

    def test_hwrng_rejects_symlink_and_short_eof(self) -> None:
        link = self.root / "hwrng_link"
        os.symlink(self.hwrng, link)
        with self.assertRaises(HwrngUnavailableError):
            read_hwrng_bytes(link, nbytes=16)

        short = self.root / "short_hwrng"
        short.write_bytes(b"\x01\x02")
        with self.assertRaises(HwrngUnavailableError):
            read_hwrng_bytes(short, nbytes=16)

    def test_path_confinement_rejects_traversal_symlinks_dirs_and_oversized(
        self,
    ) -> None:
        canary = self.root / "canary.txt"
        canary.write_bytes(b"SECRET-CANARY")
        escape_link = self.ring_dir / "escape.dlf"
        os.symlink(canary, escape_link)
        internal_link = self.ring_dir / "internal.dlf"
        os.symlink(self.segments[0][1], internal_link)
        subdir = self.ring_dir / "subdir"
        subdir.mkdir()

        for bad in (
            "../canary.txt",
            str(canary),
            "sub/seg.dlf",
            "seg\x00.dlf",
            "",
            ".",
            "..",
        ):
            res = hash_confined_ring_file(bad, ring_dirs=(self.ring_dir,))
            self.assertFalse(res["ok"])
            self.assertEqual(res["err"], "invalid_name")

        for link_name in ("escape.dlf", "internal.dlf"):
            res = hash_confined_ring_file(link_name, ring_dirs=(self.ring_dir,))
            self.assertFalse(res["ok"])
            self.assertEqual(res["err"], "invalid_path")

        res_dir = hash_confined_ring_file("subdir", ring_dirs=(self.ring_dir,))
        self.assertFalse(res_dir["ok"])

        res_big = hash_confined_ring_file(
            self.segments[0][0],
            ring_dirs=(self.ring_dir,),
            max_bytes=16,
        )
        self.assertFalse(res_big["ok"])
        self.assertEqual(res_big["err"], "too_large")

    def test_usb_prefixed_ring_files_disambiguate_and_enforce_confinement(
        self,
    ) -> None:
        usb_ring = self.root / "usb_ring"
        usb_ring.mkdir()

        shared_name = "0001.dlf"
        local_payload = b"LOCAL-RING-COLLISION-PAYLOAD-0001"
        usb_payload = b"USB-RING-COLLISION-PAYLOAD-0001!!"
        (self.ring_dir / shared_name).write_bytes(local_payload)
        (usb_ring / shared_name).write_bytes(usb_payload)
        local_sha = hashlib.sha256(local_payload).hexdigest()
        usb_sha = hashlib.sha256(usb_payload).hexdigest()

        # Direct hash_confined_ring_file checks
        res_local = hash_confined_ring_file(shared_name, ring_dirs=(self.ring_dir, usb_ring))
        self.assertTrue(res_local["ok"])
        self.assertEqual(res_local["sha256"], local_sha)
        self.assertEqual(res_local["name"], shared_name)

        res_usb = hash_confined_ring_file("usb__" + shared_name, ring_dirs=(self.ring_dir, usb_ring))
        self.assertTrue(res_usb["ok"])
        self.assertEqual(res_usb["sha256"], usb_sha)
        self.assertEqual(res_usb["name"], "usb__" + shared_name)

        # Strict confinement: usb__ prefix must NOT fall back to local ring
        res_no_usb = hash_confined_ring_file("usb__" + shared_name, ring_dirs=(self.ring_dir,))
        self.assertFalse(res_no_usb["ok"])
        self.assertEqual(res_no_usb["err"], "missing")

        # Malformed usb__ prefixed names rejected
        for bad in ("usb__", "usb__.", "usb__..", "usb__../canary.txt", "usb__a/b.dlf"):
            res_bad = hash_confined_ring_file(bad, ring_dirs=(self.ring_dir, usb_ring))
            self.assertFalse(res_bad["ok"])
            self.assertEqual(res_bad["err"], "invalid_name")

        # Legacy unprefixed USB-only file still resolves via fallback
        legacy_usb = "legacy_usb_only.dlf"
        legacy_bytes = b"LEGACY-USB-ONLY-FILE"
        (usb_ring / legacy_usb).write_bytes(legacy_bytes)
        res_legacy = hash_confined_ring_file(legacy_usb, ring_dirs=(self.ring_dir, usb_ring))
        self.assertTrue(res_legacy["ok"])
        self.assertEqual(res_legacy["sha256"], hashlib.sha256(legacy_bytes).hexdigest())

        # End-to-end seal_ring_manifest + verify_ledger_and_files with colliding filenames
        dual_db = self.root / "dual_rf.db"
        conn = sqlite3.connect(str(dual_db))
        try:
            conn.execute(
                "CREATE TABLE ring_manifest(path TEXT PRIMARY KEY, size INTEGER, sha TEXT, ts REAL)"
            )
            conn.execute(
                "INSERT INTO ring_manifest VALUES(?,?,?,?)",
                (shared_name, len(local_payload), local_sha[:32], 1700000001.0),
            )
            conn.execute(
                "INSERT INTO ring_manifest VALUES(?,?,?,?)",
                ("usb__" + shared_name, len(usb_payload), usb_sha[:32], 1700000002.0),
            )
            conn.commit()
        finally:
            conn.close()

        dual_out = self.root / "dual_out"
        seal_res = seal_ring_manifest(
            out_dir=dual_out,
            rfdb_path=dual_db,
            ring_dirs=(self.ring_dir, usb_ring),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(seal_res["state"], STATE_LIVE_VAULT_SEALED)
        self.assertEqual(seal_res["sealed_new"], 2)
        self.assertEqual(seal_res["skipped"], [])

        ver = verify_ledger_and_files(
            ledger_path=dual_out / "vault_ledger.db",
            key_path=dual_out / "vault_key.json",
            ring_dirs=(self.ring_dir, usb_ring),
        )
        self.assertTrue(ver["passed"], ver)
        self.assertEqual(ver["verified_count"], 2)
        self.assertEqual(ver["errors"], [])

    def test_five_column_ring_manifest_seals_local_and_usb_diag_excludes_remote(
        self,
    ) -> None:
        from deck.lab.vault_sentinel.vault_ledger import (
            probe_ring_manifest,
            read_ring_manifest_rows,
        )

        usb_ring = self.root / "five_col_rings" / "usb_ring"
        usb_ring.mkdir(parents=True)

        shared_name = "seg_5col_0001.dlf"
        local_payload = b"LOCAL-5COL-PAYLOAD"
        usb_payload = b"USB-DIAG-5COL-PAYLOAD"
        (self.ring_dir / shared_name).write_bytes(local_payload)
        (usb_ring / shared_name).write_bytes(usb_payload)
        local_sha = hashlib.sha256(local_payload).hexdigest()
        usb_sha = hashlib.sha256(usb_payload).hexdigest()

        five_col_db = self.root / "five_col_rf.db"
        conn = sqlite3.connect(str(five_col_db))
        try:
            conn.execute(
                "CREATE TABLE ring_manifest("
                "path TEXT, size INTEGER, sha TEXT, ts REAL, "
                "node_id TEXT NOT NULL DEFAULT 'tb-x704v', "
                "PRIMARY KEY(node_id, path))"
            )
            conn.execute(
                "INSERT INTO ring_manifest VALUES(?,?,?,?,?)",
                (shared_name, len(local_payload), local_sha[:32], 1700000001.0, "tb-x704v"),
            )
            conn.execute(
                "INSERT INTO ring_manifest VALUES(?,?,?,?,?)",
                ("usb__" + shared_name, len(usb_payload), usb_sha[:32], 1700000002.0, "i9-com3"),
            )
            conn.execute(
                "INSERT INTO ring_manifest VALUES(?,?,?,?,?)",
                ("scout_remote.dlf", 999, "deadbeef", 1700000003.0, "scout"),
            )
            conn.commit()
        finally:
            conn.close()

        probe = probe_ring_manifest(rfdb_path=five_col_db, ring_dirs=(self.ring_dir, usb_ring))
        self.assertTrue(probe["accessible"])
        self.assertEqual(probe["ring_manifest_rows"], 2)

        rows = read_ring_manifest_rows(rfdb_path=five_col_db)
        self.assertEqual([r["file_name"] for r in rows], [shared_name, "usb__" + shared_name])

        five_col_out = self.root / "five_col_out"
        seal_res = seal_ring_manifest(
            out_dir=five_col_out,
            rfdb_path=five_col_db,
            ring_dirs=(self.ring_dir, usb_ring),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(seal_res["state"], STATE_LIVE_VAULT_SEALED)
        self.assertEqual(seal_res["sealed_new"], 2)
        self.assertEqual(seal_res["skipped"], [])

        ver = verify_ledger_and_files(
            ledger_path=five_col_out / "vault_ledger.db",
            key_path=five_col_out / "vault_key.json",
            ring_dirs=(self.ring_dir, usb_ring),
        )
        self.assertTrue(ver["passed"], ver)
        self.assertEqual(ver["verified_count"], 2)
        self.assertEqual(ver["errors"], [])

    def test_local_ring_node_ids_standalone_fallback_and_deduplication(self) -> None:
        import builtins
        from deck.lab.vault_sentinel.vault_ledger import _get_local_ring_node_ids

        real_import = builtins.__import__

        def _block_rfdb_fleet(name, *args, **kwargs):
            if name in ("deck.rfdb_fleet", "rfdb_fleet"):
                raise ImportError(f"blocked {name}")
            return real_import(name, *args, **kwargs)

        with mock.patch.object(builtins, "__import__", side_effect=_block_rfdb_fleet):
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("DECK_NODE_ID", None)
                self.assertEqual(_get_local_ring_node_ids(), ("tb-x704v", "i9-com3"))
            with mock.patch.dict(os.environ, {"DECK_NODE_ID": "deck-alt"}):
                self.assertEqual(_get_local_ring_node_ids(), ("deck-alt", "i9-com3"))
            with mock.patch.dict(os.environ, {"DECK_NODE_ID": "i9-com3"}):
                self.assertEqual(_get_local_ring_node_ids(), ("i9-com3",))

    def test_epoch_rollover_signed_checkpoints_verify_and_idempotent_reseal(
        self,
    ) -> None:
        res = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
            max_epoch_bytes=600,
        )
        self.assertEqual(res["state"], STATE_LIVE_VAULT_SEALED)
        self.assertEqual(res["sealed_new"], 5)
        self.assertEqual(res["total_sealed"], 5)

        ledger_path = self.out_dir / "vault_ledger.db"
        ver = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=self.out_dir / "vault_key.json",
            ring_dirs=(self.ring_dir,),
        )
        self.assertTrue(ver["passed"], ver)
        self.assertEqual(ver["verified_count"], 5)
        self.assertGreaterEqual(ver["epochs_verified"], 3)
        self.assertEqual(ver["verified_checkpoints"], ver["epochs_verified"] - 1)
        self.assertEqual(ver["errors"], [])

        # Export multi-epoch JSONL snapshot and confirm every rolled-over epoch
        # starts with a signed checkpoint linking to the prior epoch
        exported_jsonl = self.root / "exported" / "vault_ledger.jsonl"
        export_ledger_to_jsonl(ledger_path, exported_jsonl, multi_epoch=True)
        epochs = discover_ledger_epochs(exported_jsonl)
        self.assertEqual(len(epochs), ver["epochs_verified"])
        self.assertEqual(epochs[-1], exported_jsonl)
        for idx in range(1, len(epochs)):
            first_line = (
                epochs[idx].read_text(encoding="utf-8").splitlines()[0]
            )
            ckpt = json.loads(first_line)
            self.assertEqual(ckpt["row_type"], CHECKPOINT_ROW_TYPE)
            self.assertEqual(ckpt["prev_epoch_file"], epochs[idx - 1].name)
            prev_last = json.loads(
                epochs[idx - 1].read_text(encoding="utf-8").splitlines()[-1]
            )
            self.assertEqual(ckpt["prev_epoch_seq"], prev_last["seq"])
            self.assertEqual(ckpt["prev_chain_hash"], prev_last["chain_hash"])

        ver_exported = verify_ledger_and_files(
            ledger_path=exported_jsonl,
            key_path=self.out_dir / "vault_key.json",
            ring_dirs=(self.ring_dir,),
        )
        self.assertTrue(ver_exported["passed"], ver_exported)
        self.assertEqual(ver_exported["verified_count"], 5)
        self.assertEqual(ver_exported["epochs_verified"], len(epochs))
        self.assertEqual(ver_exported["verified_checkpoints"], len(epochs) - 1)

        # Re-running seal_ring_manifest must produce zero duplicate seals
        res2 = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
            max_epoch_bytes=600,
        )
        self.assertEqual(res2["sealed_new"], 0)
        self.assertEqual(res2["total_sealed"], 5)

        # Tamper self-check must also pass across multi-epoch SQLite ledgers
        tamper = run_tamper_detection_check(
            ledger_path=ledger_path,
            key_path=self.out_dir / "vault_key.json",
            ring_dirs=(self.ring_dir,),
            out_dir=self.out_dir,
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertTrue(tamper["passed"], tamper)
        self.assertTrue(tamper["file_tamper_detected"])
        self.assertTrue(tamper["ledger_tamper_detected"])
        self.assertTrue(tamper["eviction_tamper_detected"])
        self.assertTrue(tamper["eviction_key_trusted"])

        # Removing an intermediate archived epoch in exported JSONL must break verification
        epochs[1].unlink()
        ver_missing = verify_ledger_and_files(
            ledger_path=exported_jsonl,
            key_path=self.out_dir / "vault_key.json",
            ring_dirs=(self.ring_dir,),
        )
        self.assertFalse(ver_missing["passed"])
        self.assertTrue(len(ver_missing["errors"]) > 0)

    def test_tamper_detection_check_handles_usb_prefixed_segments(self) -> None:
        usb_ring = self.root / "usb_ring"
        usb_ring.mkdir()
        usb_db = self.root / "usb_only_rf.db"
        conn = sqlite3.connect(str(usb_db))
        try:
            conn.execute(
                "CREATE TABLE ring_manifest(path TEXT PRIMARY KEY, size INTEGER, sha TEXT, ts REAL)"
            )
            for idx in range(1, 4):
                raw_name = f"usb_seg_{idx:03d}.dlf"
                payload = f"USB-RING-SEGMENT-{idx:03d}-PAYLOAD-".encode("ascii") * 32
                (usb_ring / raw_name).write_bytes(payload)
                digest = hashlib.sha256(payload).hexdigest()
                conn.execute(
                    "INSERT INTO ring_manifest VALUES(?,?,?,?)",
                    (f"usb__{raw_name}", len(payload), digest, 1760000100.0 + idx),
                )
            conn.commit()
        finally:
            conn.close()

        usb_out = self.root / "usb_out"
        seal_res = seal_ring_manifest(
            out_dir=usb_out,
            rfdb_path=usb_db,
            ring_dirs=(self.ring_dir, usb_ring),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(seal_res["state"], STATE_LIVE_VAULT_SEALED)
        self.assertEqual(seal_res["sealed_new"], 3)

        report = run_tamper_detection_check(
            ledger_path=usb_out / "vault_ledger.db",
            key_path=usb_out / "vault_key.json",
            ring_dirs=(self.ring_dir, usb_ring),
            out_dir=usb_out,
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertTrue(report["passed"], report)
        self.assertTrue(report["file_tamper_detected"], report)
        self.assertTrue(report["ledger_tamper_detected"], report)
        self.assertTrue(report["eviction_tamper_detected"], report)
        self.assertTrue(report["eviction_key_trusted"], report)
        file_errs = [e["err"] for e in report["file_tamper_errors"]]
        self.assertIn("file_sha_mismatch", file_errs)

    def test_verify_rejects_extra_json_keys(self) -> None:
        seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        ledger_path = self.out_dir / "vault_ledger.jsonl"
        export_ledger_to_jsonl(self.out_dir / "vault_ledger.db", ledger_path)
        lines = ledger_path.read_text(encoding="utf-8").splitlines()
        row = json.loads(lines[0])
        row["unexpected_injected_key"] = "evil"
        lines[0] = json.dumps(row, sort_keys=True, separators=(",", ":"))
        ledger_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        ver = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=self.out_dir / "vault_key.json",
            ring_dirs=(self.ring_dir,),
        )
        self.assertFalse(ver["passed"])
        errs = [e["err"] for e in ver["errors"]]
        self.assertIn("unexpected_keys", errs)

    def test_verify_rejects_invalid_algorithm(self) -> None:
        seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        ledger_path = self.out_dir / "vault_ledger.db"
        key_meta = json.loads(
            (self.out_dir / "vault_key.json").read_text(encoding="utf-8")
        )
        key_bytes = bytes.fromhex(key_meta["key_hex"])

        # Mutate the last row's algorithm to "NONE" and re-sign it so only
        # explicit algorithm validation catches the downgrade.
        conn = sqlite3.connect(str(ledger_path))
        try:
            row = conn.execute(
                "SELECT seq, file_name, size, sha256, prev_chain_hash, ts, hwrng_nonce, key_id "
                "FROM ledger_rows ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            core = {
                "seq": row[0],
                "file_name": row[1],
                "size": row[2],
                "sha256": row[3],
                "prev_chain_hash": row[4],
                "ts": row[5],
                "hwrng_nonce": row[6],
                "key_id": row[7],
                "algorithm": "NONE",
            }
            new_chain = compute_chain_hash(core)
            new_sig = compute_entry_signature(key_bytes, core, new_chain)
            conn.execute(
                "UPDATE ledger_rows SET algorithm = ?, chain_hash = ?, signature = ? WHERE seq = ?",
                ("NONE", new_chain, new_sig, row[0]),
            )
            conn.commit()
        finally:
            conn.close()

        ver = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=self.out_dir / "vault_key.json",
            ring_dirs=(self.ring_dir,),
        )
        self.assertFalse(ver["passed"])
        errs = [e["err"] for e in ver["errors"]]
        self.assertIn("invalid_algorithm", errs)

    def test_verify_rejects_symlinked_active_ledger_archived_epoch_and_key(
        self,
    ) -> None:
        res = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
            max_epoch_bytes=600,
        )
        self.assertEqual(res["state"], STATE_LIVE_VAULT_SEALED)
        db_path = self.out_dir / "vault_ledger.db"
        ledger_path = self.out_dir / "vault_ledger.jsonl"
        export_ledger_to_jsonl(db_path, ledger_path, multi_epoch=True)
        for p in (db_path, *sqlite_sidecar_paths(db_path)):
            if p.exists() or p.is_symlink():
                p.unlink()
        key_path = self.out_dir / "vault_key.json"
        epochs = discover_ledger_epochs(ledger_path)
        self.assertGreaterEqual(len(epochs), 3)

        # 1. Replace active vault_ledger.jsonl with a symlink while archived epochs exist
        active_backup = self.root / "active_copy.jsonl"
        active_backup.write_bytes(ledger_path.read_bytes())
        ledger_path.unlink()
        os.symlink(active_backup, ledger_path)

        epochs_found, symlinks_found = discover_ledger_epochs_strict(ledger_path)
        self.assertIn(ledger_path, symlinks_found)
        self.assertNotIn(ledger_path, epochs_found)

        ver_active_sym = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir,),
        )
        self.assertFalse(ver_active_sym["passed"])
        self.assertIn("symlink_rejected", [e["err"] for e in ver_active_sym["errors"]])

        # Dangling symlink at active ledger must also fail verification and Gate 3
        ledger_path.unlink()
        os.symlink(self.root / "nonexistent_target.jsonl", ledger_path)
        ver_dangling = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir,),
        )
        self.assertFalse(ver_dangling["passed"])
        self.assertIn("symlink_rejected", [e["err"] for e in ver_dangling["errors"]])
        gates_res = evaluate_all_gates(out_dir=self.out_dir, ring_dirs=(self.ring_dir,))
        self.assertEqual(gates_res["gates"][2]["status"], "FAIL")

        # Restore active ledger
        ledger_path.unlink()
        ledger_path.write_bytes(active_backup.read_bytes())

        # 2. Replace archived epoch with a symlink
        archived_epoch = epochs[0]
        archived_backup = self.root / "archived_copy.jsonl"
        archived_backup.write_bytes(archived_epoch.read_bytes())
        archived_epoch.unlink()
        os.symlink(archived_backup, archived_epoch)

        ver_arch_sym = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir,),
        )
        self.assertFalse(ver_arch_sym["passed"])
        self.assertIn("symlink_rejected", [e["err"] for e in ver_arch_sym["errors"]])

        # Restore archived epoch
        archived_epoch.unlink()
        archived_epoch.write_bytes(archived_backup.read_bytes())

        # 3. Replace vault_key.json with a symlink
        key_backup = self.root / "key_copy.json"
        key_backup.write_bytes(key_path.read_bytes())
        key_path.unlink()
        os.symlink(key_backup, key_path)

        ver_key_sym = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir,),
        )
        self.assertFalse(ver_key_sym["passed"])
        self.assertIn("symlink_rejected", [e["err"] for e in ver_key_sym["errors"]])

    def test_rollover_recovery_after_enospc_before_staging(self) -> None:
        # Simulate a database write failure at epoch rollover in SQLite WAL;
        # the transaction must roll back cleanly leaving prior committed rows intact.
        from deck.lab.vault_sentinel import vault_ledger as vl_mod

        real_insert = vl_mod._insert_sqlite_row
        calls = {"ckpt": 0}

        def _fail_on_first_checkpoint(conn, *, epoch_id, epoch_row_idx, entry):
            if entry.get("row_type") == CHECKPOINT_ROW_TYPE and calls["ckpt"] == 0:
                calls["ckpt"] += 1
                raise sqlite3.OperationalError("database or disk is full")
            return real_insert(
                conn, epoch_id=epoch_id, epoch_row_idx=epoch_row_idx, entry=entry
            )

        with mock.patch(
            "deck.lab.vault_sentinel.vault_ledger._insert_sqlite_row",
            side_effect=_fail_on_first_checkpoint,
        ):
            res_fail = seal_ring_manifest(
                out_dir=self.out_dir,
                rfdb_path=self.rfdb,
                ring_dirs=(self.ring_dir,),
                hwrng_path=self.hwrng,
                max_epoch_bytes=600,
            )
            self.assertEqual(res_fail["state"], STATE_DEGRADED_LEDGER_CORRUPT)
            self.assertEqual(res_fail["error"]["err"], "database_corrupt")

        ledger_path = self.out_dir / "vault_ledger.db"
        self.assertTrue(ledger_path.is_file())
        ver_mid = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=self.out_dir / "vault_key.json",
            ring_dirs=(self.ring_dir,),
        )
        self.assertTrue(ver_mid["passed"], ver_mid)

        # Next run recovers and seals all remaining segments with a valid chain
        res = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
            max_epoch_bytes=600,
        )
        self.assertEqual(res["state"], STATE_LIVE_VAULT_SEALED)
        self.assertEqual(res["total_sealed"], 5)
        ver = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=self.out_dir / "vault_key.json",
            ring_dirs=(self.ring_dir,),
        )
        self.assertTrue(ver["passed"], ver)
        self.assertEqual(ver["verified_count"], 5)

    def test_rollover_recovery_after_crash_between_archive_and_promote(self) -> None:
        # Simulate a crash AFTER inserting the checkpoint row but BEFORE committing
        # the segment row at an epoch boundary; SQLite rolls back atomically so no
        # missing_checkpoint or orphaned checkpoint exists.
        from deck.lab.vault_sentinel import vault_ledger as vl_mod

        real_insert = vl_mod._insert_sqlite_row
        saw_ckpt = {"flag": False, "crashed": False}

        def _crash_after_checkpoint_insert(conn, *, epoch_id, epoch_row_idx, entry):
            if entry.get("row_type") == CHECKPOINT_ROW_TYPE and not saw_ckpt["crashed"]:
                saw_ckpt["flag"] = True
                return real_insert(
                    conn, epoch_id=epoch_id, epoch_row_idx=epoch_row_idx, entry=entry
                )
            if saw_ckpt["flag"] and not saw_ckpt["crashed"]:
                saw_ckpt["crashed"] = True
                raise sqlite3.OperationalError("simulated power loss mid-rollover")
            return real_insert(
                conn, epoch_id=epoch_id, epoch_row_idx=epoch_row_idx, entry=entry
            )

        with mock.patch(
            "deck.lab.vault_sentinel.vault_ledger._insert_sqlite_row",
            side_effect=_crash_after_checkpoint_insert,
        ):
            res_crash = seal_ring_manifest(
                out_dir=self.out_dir,
                rfdb_path=self.rfdb,
                ring_dirs=(self.ring_dir,),
                hwrng_path=self.hwrng,
                max_epoch_bytes=600,
            )
        self.assertEqual(res_crash["state"], STATE_DEGRADED_LEDGER_CORRUPT)
        self.assertTrue(saw_ckpt["crashed"])

        ledger_path = self.out_dir / "vault_ledger.db"
        # Prior committed chain must remain 100% intact with zero missing_checkpoint
        ver_after_crash = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=self.out_dir / "vault_key.json",
            ring_dirs=(self.ring_dir,),
        )
        self.assertTrue(ver_after_crash["passed"], ver_after_crash)
        self.assertEqual(ver_after_crash["verified_checkpoints"], 0)

        # Next run seals remaining segments cleanly with valid checkpoint linkage
        res = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
            max_epoch_bytes=600,
        )
        self.assertEqual(res["state"], STATE_LIVE_VAULT_SEALED)
        self.assertEqual(res["total_sealed"], 5)

        ver = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=self.out_dir / "vault_key.json",
            ring_dirs=(self.ring_dir,),
        )
        self.assertTrue(ver["passed"], ver)
        self.assertEqual(ver["verified_count"], 5)
        self.assertGreaterEqual(ver["verified_checkpoints"], 2)

    def test_rollover_recovery_without_staging_file_or_with_corrupt_staging(
        self,
    ) -> None:
        # Seal 2 segments first, export to legacy JSONL, then simulate archived epoch + missing active ledger
        db2 = self.root / "rf2.db"
        _create_rfdb_with_segments(db2, self.ring_dir, count=2)
        res1 = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=db2,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(res1["sealed_new"], 2)

        db_path = self.out_dir / "vault_ledger.db"
        ledger_path = self.out_dir / "vault_ledger.jsonl"
        export_ledger_to_jsonl(db_path, ledger_path)
        db_path.unlink()
        archive_path = self.out_dir / "vault_ledger.000001.jsonl"
        staging_path = _rollover_staging_path(ledger_path)
        os.replace(str(ledger_path), str(archive_path))
        # Leave a corrupted partial staging file behind
        staging_path.write_text('{"row_type":"checkpoint","seq":', encoding="utf-8")

        # Next run recovers legacy JSONL rollover, migrates to SQLite WAL, and seals remaining 3
        res2 = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(res2["state"], STATE_LIVE_VAULT_SEALED)
        self.assertEqual(res2["sealed_new"], 3)
        self.assertEqual(res2["total_sealed"], 5)
        self.assertFalse(staging_path.exists())

        ver = verify_ledger_and_files(
            ledger_path=db_path,
            key_path=self.out_dir / "vault_key.json",
            ring_dirs=(self.ring_dir,),
        )
        self.assertTrue(ver["passed"], ver)
        self.assertEqual(ver["verified_count"], 5)
        self.assertEqual(ver["verified_checkpoints"], 1)

    def test_truncated_trailing_line_and_missing_fields_return_structured_corruption(
        self,
    ) -> None:
        db3 = self.root / "rf3.db"
        _create_rfdb_with_segments(db3, self.ring_dir, count=3)
        res = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=db3,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(res["sealed_new"], 3)

        db_path = self.out_dir / "vault_ledger.db"
        ledger_path = self.out_dir / "vault_ledger.jsonl"
        export_ledger_to_jsonl(db_path, ledger_path)
        db_path.unlink()
        original_content = ledger_path.read_text(encoding="utf-8")
        truncated_content = original_content + '{"seq":4,"file_name":"seg_004'
        ledger_path.write_text(truncated_content, encoding="utf-8")

        ver = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=self.out_dir / "vault_key.json",
            ring_dirs=(self.ring_dir,),
        )
        self.assertFalse(ver["passed"])
        self.assertIn("malformed_row", [e["err"] for e in ver["errors"]])

        # seal_ring_manifest returns structured DEGRADED_LEDGER_CORRUPT without raising or truncating
        seal_corrupt = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(seal_corrupt["state"], STATE_DEGRADED_LEDGER_CORRUPT)
        self.assertEqual(seal_corrupt["error"]["err"], "malformed_row")
        self.assertEqual(seal_corrupt["sealed_new"], 0)
        self.assertEqual(seal_corrupt["synthetic_records"], 0)
        # Must NOT silently delete or rewrite corrupted ledger rows
        self.assertEqual(ledger_path.read_text(encoding="utf-8"), truncated_content)

        # Valid JSON object missing required fields must also return structured corruption
        missing_fields_content = original_content + '{"unexpected":"only"}\n'
        ledger_path.write_text(missing_fields_content, encoding="utf-8")
        seal_missing = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(seal_missing["state"], STATE_DEGRADED_LEDGER_CORRUPT)
        self.assertEqual(seal_missing["error"]["err"], "missing_fields")
        self.assertEqual(ledger_path.read_text(encoding="utf-8"), missing_fields_content)

    def test_missing_signing_key_on_non_empty_ledger_fails_closed(self) -> None:
        db3 = self.root / "rf3_missing_key.db"
        _create_rfdb_with_segments(db3, self.ring_dir, count=3)
        res = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=db3,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(res["state"], STATE_LIVE_VAULT_SEALED)
        self.assertEqual(res["sealed_new"], 3)

        ledger_path = self.out_dir / "vault_ledger.db"
        key_path = self.out_dir / "vault_key.json"
        original_ledger = ledger_path.read_bytes()
        key_path.unlink()

        seal_res = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(seal_res["state"], STATE_DEGRADED_LEDGER_CORRUPT)
        self.assertEqual(seal_res["error"]["err"], "missing_key")
        self.assertEqual(seal_res["error"]["file"], "vault_key.json")
        self.assertEqual(seal_res["error"]["line"], 0)
        self.assertEqual(seal_res["sealed_new"], 0)
        self.assertEqual(seal_res["total_sealed"], 3)
        self.assertIsNone(seal_res["key_id"])
        self.assertEqual(seal_res["synthetic_records"], 0)
        self.assertFalse(key_path.exists())
        self.assertEqual(ledger_path.read_bytes(), original_ledger)

        # Direct callers preserve default allow_create=True behavior
        direct_key_path = self.root / "direct_vault_key.json"
        key_bytes, meta = anchor_or_load_signing_key(
            key_path=direct_key_path,
            hwrng_path=self.hwrng,
        )
        self.assertEqual(len(key_bytes), 32)
        self.assertTrue(direct_key_path.is_file())
        self.assertEqual(meta["algorithm"], "HMAC-SHA256")

    def test_malformed_signing_key_metadata_returns_structured_corruption(self) -> None:
        key_path = self.out_dir / "vault_key.json"
        ledger_path = self.out_dir / "vault_ledger.jsonl"
        self.out_dir.mkdir(parents=True, exist_ok=True)

        valid_hex = "ab" * 32
        cases = [
            ("{not-valid-json", "invalid_key_file"),
            (json.dumps(["not", "a", "dict"]), "invalid_key_file"),
            (
                json.dumps(
                    {
                        "algorithm": "SHA1",
                        "key_hex": valid_hex,
                        "key_id": "0" * 16,
                    }
                ),
                "invalid_key_file",
            ),
            (
                json.dumps(
                    {
                        "algorithm": "HMAC-SHA256",
                        "key_hex": "ab" * 16,
                        "key_id": "0" * 16,
                    }
                ),
                "invalid_key_file",
            ),
            (
                json.dumps(
                    {
                        "algorithm": "HMAC-SHA256",
                        "key_hex": "zz" * 32,
                        "key_id": "0" * 16,
                    }
                ),
                "invalid_key_file",
            ),
            (
                json.dumps(
                    {
                        "algorithm": "HMAC-SHA256",
                        "key_hex": valid_hex,
                        "key_id": "0" * 16,
                    }
                ),
                "key_id_mismatch",
            ),
        ]

        for raw_key, expected_err in cases:
            key_path.write_text(raw_key, encoding="utf-8")
            res = seal_ring_manifest(
                out_dir=self.out_dir,
                rfdb_path=self.rfdb,
                ring_dirs=(self.ring_dir,),
                hwrng_path=self.hwrng,
            )
            self.assertEqual(res["state"], STATE_DEGRADED_LEDGER_CORRUPT, raw_key)
            self.assertEqual(res["error"]["err"], expected_err, raw_key)
            self.assertEqual(res["error"]["file"], "vault_key.json")
            self.assertEqual(res["error"]["line"], 0)
            self.assertEqual(res["sealed_new"], 0)
            self.assertEqual(res["synthetic_records"], 0)
            self.assertEqual(key_path.read_text(encoding="utf-8"), raw_key)
            self.assertFalse(ledger_path.exists())

    def test_tampered_ledger_row_before_resealing_fails_closed(self) -> None:
        db3 = self.root / "rf3_tamper_reseal.db"
        _create_rfdb_with_segments(db3, self.ring_dir, count=3)
        res = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=db3,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(res["state"], STATE_LIVE_VAULT_SEALED)
        self.assertEqual(res["sealed_new"], 3)

        db_path = self.out_dir / "vault_ledger.db"
        ledger_path = self.out_dir / "vault_ledger.jsonl"
        export_ledger_to_jsonl(db_path, ledger_path)
        db_path.unlink()
        orig_lines = ledger_path.read_text(encoding="utf-8").splitlines()
        orig_rows = [json.loads(line) for line in orig_lines]

        # 1. Tamper row 1 sha256 -> chain_hash_mismatch on line 1
        rows_bad_sha = [dict(r) for r in orig_rows]
        rows_bad_sha[0]["sha256"] = "0" * 64
        bad_sha_text = "\n".join(json.dumps(r) for r in rows_bad_sha) + "\n"
        ledger_path.write_text(bad_sha_text, encoding="utf-8")
        res_sha = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(res_sha["state"], STATE_DEGRADED_LEDGER_CORRUPT)
        self.assertEqual(res_sha["error"]["err"], "chain_hash_mismatch")
        self.assertEqual(res_sha["error"]["file"], "vault_ledger.jsonl")
        self.assertEqual(res_sha["error"]["line"], 1)
        self.assertEqual(res_sha["sealed_new"], 0)
        self.assertEqual(ledger_path.read_text(encoding="utf-8"), bad_sha_text)

        # 2. Tamper row 2 signature -> signature_mismatch on line 2
        rows_bad_sig = [dict(r) for r in orig_rows]
        rows_bad_sig[1]["signature"] = "f" * 64
        bad_sig_text = "\n".join(json.dumps(r) for r in rows_bad_sig) + "\n"
        ledger_path.write_text(bad_sig_text, encoding="utf-8")
        res_sig = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(res_sig["state"], STATE_DEGRADED_LEDGER_CORRUPT)
        self.assertEqual(res_sig["error"]["err"], "signature_mismatch")
        self.assertEqual(res_sig["error"]["file"], "vault_ledger.jsonl")
        self.assertEqual(res_sig["error"]["line"], 2)
        self.assertEqual(res_sig["sealed_new"], 0)
        self.assertEqual(ledger_path.read_text(encoding="utf-8"), bad_sig_text)

        # 3. Unexpected extra key on row 1 -> unexpected_keys on line 1
        rows_extra = [dict(r) for r in orig_rows]
        rows_extra[0]["injected"] = "evil"
        extra_text = "\n".join(json.dumps(r) for r in rows_extra) + "\n"
        ledger_path.write_text(extra_text, encoding="utf-8")
        res_extra = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(res_extra["state"], STATE_DEGRADED_LEDGER_CORRUPT)
        self.assertEqual(res_extra["error"]["err"], "unexpected_keys")
        self.assertEqual(res_extra["error"]["line"], 1)
        self.assertEqual(ledger_path.read_text(encoding="utf-8"), extra_text)

        # 4. Mismatched key_id on row 1 -> key_id_mismatch on line 1
        rows_key = [dict(r) for r in orig_rows]
        rows_key[0]["key_id"] = "deadbeef00000000"
        key_text = "\n".join(json.dumps(r) for r in rows_key) + "\n"
        ledger_path.write_text(key_text, encoding="utf-8")
        res_key = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(res_key["state"], STATE_DEGRADED_LEDGER_CORRUPT)
        self.assertEqual(res_key["error"]["err"], "key_id_mismatch")
        self.assertEqual(res_key["error"]["line"], 1)
        self.assertEqual(ledger_path.read_text(encoding="utf-8"), key_text)

    def test_interrupted_rollover_validates_archived_epochs_before_recovery(
        self,
    ) -> None:
        db2 = self.root / "rf2_rollover_verify.db"
        _create_rfdb_with_segments(db2, self.ring_dir, count=2)
        res1 = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=db2,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(res1["state"], STATE_LIVE_VAULT_SEALED)
        self.assertEqual(res1["sealed_new"], 2)

        db_path = self.out_dir / "vault_ledger.db"
        ledger_path = self.out_dir / "vault_ledger.jsonl"
        export_ledger_to_jsonl(db_path, ledger_path)
        for p in (db_path, *sqlite_sidecar_paths(db_path)):
            if p.exists() or p.is_symlink():
                p.unlink()
        archive_path = self.out_dir / "vault_ledger.000001.jsonl"
        key_path = self.out_dir / "vault_key.json"
        saved_key = key_path.read_text(encoding="utf-8")
        os.replace(str(ledger_path), str(archive_path))
        valid_archive_text = archive_path.read_text(encoding="utf-8")

        # 1. Missing key with archived epoch fails closed without recovering or minting key
        key_path.unlink()
        res_missing_key = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(res_missing_key["state"], STATE_DEGRADED_LEDGER_CORRUPT)
        self.assertEqual(res_missing_key["error"]["err"], "missing_key")
        self.assertFalse(key_path.exists())
        self.assertFalse(ledger_path.exists())
        key_path.write_text(saved_key, encoding="utf-8")

        # 2. Tampered archived epoch fails closed before rollover recovery
        archived_rows = [json.loads(line) for line in valid_archive_text.splitlines()]
        archived_rows[0]["sha256"] = "1" * 64
        tampered_archive_text = "\n".join(json.dumps(r) for r in archived_rows) + "\n"
        archive_path.write_text(tampered_archive_text, encoding="utf-8")
        res_tampered = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(res_tampered["state"], STATE_DEGRADED_LEDGER_CORRUPT)
        self.assertEqual(res_tampered["error"]["err"], "chain_hash_mismatch")
        self.assertEqual(res_tampered["error"]["file"], archive_path.name)
        self.assertEqual(res_tampered["error"]["line"], 1)
        self.assertFalse(ledger_path.exists())
        self.assertEqual(archive_path.read_text(encoding="utf-8"), tampered_archive_text)

        # 3. Valid archived epoch + 0-byte empty active ledger recovers and verifies offline
        archive_path.write_text(valid_archive_text, encoding="utf-8")
        ledger_path.write_text("", encoding="utf-8")
        res_recover = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(res_recover["state"], STATE_LIVE_VAULT_SEALED)
        self.assertEqual(res_recover["sealed_new"], 3)
        self.assertEqual(res_recover["total_sealed"], 5)

        ver = verify_ledger_and_files(
            ledger_path=db_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir,),
        )
        self.assertTrue(ver["passed"], ver)
        self.assertEqual(ver["verified_count"], 5)
        self.assertEqual(ver["verified_checkpoints"], 1)

    def test_seal_ring_manifest_exclusive_lock_and_probe_coordination(self) -> None:
        lock_path = self.out_dir / "vault_sentinel.lock"
        fd = acquire_exclusive_lock(lock_path)
        self.assertIsNotNone(fd)
        try:
            contended = seal_ring_manifest(
                out_dir=self.out_dir,
                rfdb_path=self.rfdb,
                ring_dirs=(self.ring_dir,),
                hwrng_path=self.hwrng,
            )
            self.assertEqual(contended["state"], STATE_STANDBY_LOCK_CONTENTION)
            self.assertEqual(contended["sealed_new"], 0)
            self.assertEqual(contended["synthetic_records"], 0)
        finally:
            release_exclusive_lock(fd)

        # Calling via run_probe(seal_vault=True) holds the lock and coordinates without deadlock
        code, report = run_probe(
            out_dir=self.out_dir,
            env={ENV_OPT_IN: "1"},
            hwrng_path=self.hwrng,
            tracing_dir=self.root / "no_tracing",
            proc_mounts_path=self.root / "no_mounts",
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            sys_root=self.root / "no_sys",
            seal_vault=True,
            max_ledger_epoch_bytes=600,
        )
        self.assertEqual(code, 0)
        self.assertIsNotNone(report["vault_seal"])
        self.assertEqual(report["vault_seal"]["state"], STATE_LIVE_VAULT_SEALED)
        self.assertEqual(report["vault_seal"]["sealed_new"], 5)

        ver = verify_ledger_and_files(
            ledger_path=self.out_dir / "vault_ledger.db",
            key_path=self.out_dir / "vault_key.json",
            ring_dirs=(self.ring_dir,),
        )
        self.assertTrue(ver["passed"], ver)
        self.assertEqual(ver["verified_count"], 5)

    def test_seal_missing_rfdb_returns_degraded_without_orphaned_key(self) -> None:
        missing_out = self.root / "missing_rfdb_out"
        res = seal_ring_manifest(
            out_dir=missing_out,
            rfdb_path=self.root / "nonexistent_rf.db",
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(res["state"], STATE_PREFLIGHT_DEGRADED)
        self.assertEqual(res["sealed_new"], 0)
        self.assertEqual(res["total_sealed"], 0)
        self.assertIsNone(res["key_id"])
        self.assertEqual(res["synthetic_records"], 0)
        self.assertFalse((missing_out / "vault_key.json").exists())
        self.assertFalse((missing_out / "vault_ledger.jsonl").exists())

    def test_seal_empty_ring_manifest_returns_degraded_without_orphaned_key(self) -> None:
        empty_db = self.root / "empty_rf.db"
        conn = sqlite3.connect(str(empty_db))
        try:
            conn.execute(
                "CREATE TABLE ring_manifest"
                "(path TEXT PRIMARY KEY, size INTEGER, sha TEXT, ts REAL)"
            )
            conn.commit()
        finally:
            conn.close()

        empty_out = self.root / "empty_manifest_out"
        res = seal_ring_manifest(
            out_dir=empty_out,
            rfdb_path=empty_db,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(res["state"], STATE_PREFLIGHT_DEGRADED)
        self.assertEqual(res["sealed_new"], 0)
        self.assertEqual(res["total_sealed"], 0)
        self.assertIsNone(res["key_id"])
        self.assertEqual(res["synthetic_records"], 0)
        self.assertFalse((empty_out / "vault_key.json").exists())
        self.assertFalse((empty_out / "vault_ledger.jsonl").exists())

    def test_seal_all_skipped_segments_returns_degraded_not_live(self) -> None:
        skipped_db = self.root / "skipped_rf.db"
        skipped_ring = self.root / "skipped_ring"
        skipped_ring.mkdir()
        bad_file = skipped_ring / "bad_sha.dlf"
        bad_file.write_bytes(b"ACTUAL-BYTES")
        conn = sqlite3.connect(str(skipped_db))
        try:
            conn.execute(
                "CREATE TABLE ring_manifest"
                "(path TEXT PRIMARY KEY, size INTEGER, sha TEXT, ts REAL)"
            )
            conn.execute(
                "INSERT INTO ring_manifest VALUES(?,?,?,?)",
                ("missing_seg.dlf", 128, "a" * 64, 1760000001.0),
            )
            conn.execute(
                "INSERT INTO ring_manifest VALUES(?,?,?,?)",
                ("bad_sha.dlf", 12, "b" * 64, 1760000002.0),
            )
            conn.commit()
        finally:
            conn.close()

        skipped_out = self.root / "skipped_out"
        res = seal_ring_manifest(
            out_dir=skipped_out,
            rfdb_path=skipped_db,
            ring_dirs=(skipped_ring,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(res["state"], STATE_PREFLIGHT_DEGRADED)
        self.assertEqual(res["sealed_new"], 0)
        self.assertEqual(res["total_sealed"], 0)
        self.assertIsNone(res["key_id"])
        self.assertEqual(len(res["skipped"]), 2)
        self.assertEqual(res["synthetic_records"], 0)
        self.assertFalse((skipped_out / "vault_key.json").exists())
        self.assertFalse((skipped_out / "vault_ledger.jsonl").exists())

    def test_seal_all_skipped_segments_with_corrupt_or_symlink_key_fails_closed(
        self,
    ) -> None:
        skipped_db = self.root / "skipped_corrupt_key_rf.db"
        skipped_ring = self.root / "skipped_corrupt_key_ring"
        skipped_ring.mkdir()
        conn = sqlite3.connect(str(skipped_db))
        try:
            conn.execute(
                "CREATE TABLE ring_manifest"
                "(path TEXT PRIMARY KEY, size INTEGER, sha TEXT, ts REAL)"
            )
            conn.execute(
                "INSERT INTO ring_manifest VALUES(?,?,?,?)",
                ("missing_seg.dlf", 128, "a" * 64, 1760000001.0),
            )
            conn.commit()
        finally:
            conn.close()

        corrupt_out = self.root / "skipped_corrupt_key_out"
        corrupt_out.mkdir()
        (corrupt_out / "vault_key.json").write_text("{corrupt", encoding="utf-8")
        res_corrupt = seal_ring_manifest(
            out_dir=corrupt_out,
            rfdb_path=skipped_db,
            ring_dirs=(skipped_ring,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(res_corrupt["state"], STATE_DEGRADED_LEDGER_CORRUPT)
        self.assertEqual(res_corrupt["error"]["err"], "invalid_key_file")
        self.assertEqual(res_corrupt["sealed_new"], 0)
        self.assertEqual(res_corrupt["total_sealed"], 0)
        self.assertIsNone(res_corrupt["key_id"])

        symlink_out = self.root / "skipped_symlink_key_out"
        symlink_out.mkdir()
        os.symlink(self.root / "dangling_target.json", symlink_out / "vault_key.json")
        res_sym = seal_ring_manifest(
            out_dir=symlink_out,
            rfdb_path=skipped_db,
            ring_dirs=(skipped_ring,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(res_sym["state"], STATE_DEGRADED_LEDGER_CORRUPT)
        self.assertEqual(res_sym["error"]["err"], "symlink_rejected")
        self.assertEqual(res_sym["sealed_new"], 0)
        self.assertEqual(res_sym["total_sealed"], 0)
        self.assertIsNone(res_sym["key_id"])

    def test_seal_fresh_vault_hwrng_failure_does_not_leave_orphaned_key(self) -> None:
        fresh_out = self.root / "fresh_hwrng_fail_out"
        res = seal_ring_manifest(
            out_dir=fresh_out,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.root / "nonexistent_hwrng",
        )
        self.assertEqual(res["state"], STATE_STANDBY_NO_HWRNG)
        self.assertEqual(res["sealed_new"], 0)
        self.assertEqual(res["total_sealed"], 0)
        self.assertIsNone(res["key_id"])
        self.assertFalse((fresh_out / "vault_key.json").exists())
        self.assertFalse((fresh_out / "vault_ledger.jsonl").exists())

    def test_seal_corrupt_ledger_with_missing_rfdb_still_returns_corrupt(self) -> None:
        corrupt_out = self.root / "corrupt_missing_rfdb_out"
        corrupt_out.mkdir(parents=True, exist_ok=True)
        (corrupt_out / "vault_ledger.jsonl").write_text(
            "{not valid json\n", encoding="utf-8"
        )
        res = seal_ring_manifest(
            out_dir=corrupt_out,
            rfdb_path=self.root / "nonexistent_rf.db",
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(res["state"], STATE_DEGRADED_LEDGER_CORRUPT)
        self.assertEqual(res["sealed_new"], 0)
        self.assertEqual(res["total_sealed"], 0)
        self.assertFalse((corrupt_out / "vault_key.json").exists())

    def test_run_probe_seal_vault_preserves_standby_no_debugfs_when_rfdb_missing(
        self,
    ) -> None:
        probe_out = self.root / "probe_standby_out"
        code, report = run_probe(
            out_dir=probe_out,
            env={ENV_OPT_IN: "1"},
            hwrng_path=self.hwrng,
            tracing_dir=self.root / "no_tracing",
            proc_mounts_path=self.root / "no_mounts",
            rfdb_path=self.root / "nonexistent_rf.db",
            ring_dirs=(self.ring_dir,),
            sys_root=self.root / "no_sys",
            seal_vault=True,
        )
        self.assertEqual(code, 0)
        self.assertEqual(report["state"], STATE_STANDBY_NO_DEBUGFS)
        self.assertEqual(report["preflight"]["state"], STATE_STANDBY_NO_DEBUGFS)
        self.assertIsNotNone(report["vault_seal"])
        self.assertEqual(report["vault_seal"]["state"], STATE_PREFLIGHT_DEGRADED)
        self.assertEqual(report["vault_seal"]["sealed_new"], 0)
        self.assertEqual(report["vault_seal"]["total_sealed"], 0)
        self.assertIsNone(report["vault_seal"]["key_id"])
        self.assertFalse((probe_out / "vault_key.json").exists())
        self.assertFalse((probe_out / "vault_ledger.jsonl").exists())

        status = json.loads((probe_out / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["state"], STATE_STANDBY_NO_DEBUGFS)
        self.assertFalse(status["ring_manifest_ready"])
        latest = json.loads(
            (probe_out / "latest_probe.json").read_text(encoding="utf-8")
        )
        self.assertEqual(latest["state"], STATE_STANDBY_NO_DEBUGFS)
        self.assertEqual(latest["vault_seal"]["state"], STATE_PREFLIGHT_DEGRADED)

    def test_verify_fails_closed_on_non_ascii_digests_and_signatures(self) -> None:
        seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        db_path = self.out_dir / "vault_ledger.db"
        ledger_path = self.out_dir / "vault_ledger.jsonl"
        export_ledger_to_jsonl(db_path, ledger_path)
        key_path = self.out_dir / "vault_key.json"
        original_lines = ledger_path.read_text(encoding="utf-8").splitlines()

        cases = [
            ("non_ascii_chain_hash", "chain_hash", "caf\u00e9" + "0" * 60, {"chain_hash_mismatch", "signature_mismatch", "prev_hash_mismatch"}),
            ("none_chain_hash", "chain_hash", None, {"chain_hash_mismatch", "signature_mismatch", "prev_hash_mismatch"}),
            ("non_ascii_signature", "signature", "caf\u00e9" + "0" * 60, {"signature_mismatch"}),
            ("none_signature", "signature", None, {"signature_mismatch"}),
            ("non_ascii_sha256", "sha256", "caf\u00e9" + "0" * 60, {"chain_hash_mismatch", "signature_mismatch", "file_sha_mismatch"}),
            ("int_sha256", "sha256", 123456, {"chain_hash_mismatch", "signature_mismatch", "file_sha_mismatch"}),
        ]
        for label, field, bad_val, expected_errs in cases:
            with self.subTest(case=label):
                mutated = list(original_lines)
                row0 = json.loads(mutated[0])
                row0[field] = bad_val
                mutated[0] = json.dumps(row0, sort_keys=True, separators=(",", ":"))
                ledger_path.write_text("\n".join(mutated) + "\n", encoding="utf-8")

                ver = verify_ledger_and_files(
                    ledger_path=ledger_path,
                    key_path=key_path,
                    ring_dirs=(self.ring_dir,),
                )
                self.assertFalse(ver["passed"], ver)
                errs = {e["err"] for e in ver["errors"]}
                self.assertTrue(expected_errs.issubset(errs), (expected_errs, errs))

    def test_verify_fails_closed_on_malformed_size_types(self) -> None:
        # Include 0-byte and 1-byte segments so False (0) and True (1) would
        # falsely match if bool were accepted as int.
        edge_ring = self.root / "edge_ring"
        edge_ring.mkdir()
        edge_db = self.root / "edge_rf.db"
        conn = sqlite3.connect(str(edge_db))
        try:
            conn.execute(
                "CREATE TABLE ring_manifest(path TEXT PRIMARY KEY, size INTEGER, sha TEXT, ts REAL)"
            )
            for idx, (fname, payload) in enumerate(
                [("zero.dlf", b""), ("one.dlf", b"X"), ("norm.dlf", b"PAYLOAD-1234")],
                start=1,
            ):
                (edge_ring / fname).write_bytes(payload)
                digest = hashlib.sha256(payload).hexdigest()
                conn.execute(
                    "INSERT INTO ring_manifest VALUES(?,?,?,?)",
                    (fname, len(payload), digest, 1760000000.0 + idx),
                )
            conn.commit()
        finally:
            conn.close()

        edge_out = self.root / "edge_out"
        seal_ring_manifest(
            out_dir=edge_out,
            rfdb_path=edge_db,
            ring_dirs=(edge_ring,),
            hwrng_path=self.hwrng,
        )
        edge_db_ledger = edge_out / "vault_ledger.db"
        ledger_path = edge_out / "vault_ledger.jsonl"
        export_ledger_to_jsonl(edge_db_ledger, ledger_path)
        key_path = edge_out / "vault_key.json"
        original_lines = ledger_path.read_text(encoding="utf-8").splitlines()

        cases = [
            ("false_for_zero_bytes", 0, False),
            ("true_for_one_byte", 1, True),
            ("non_numeric_string", 2, "not-an-int"),
            ("numeric_string", 2, "12"),
            ("none_size", 2, None),
        ]
        for label, row_idx, bad_size in cases:
            with self.subTest(case=label):
                mutated = list(original_lines)
                row = json.loads(mutated[row_idx])
                row["size"] = bad_size
                mutated[row_idx] = json.dumps(row, sort_keys=True, separators=(",", ":"))
                ledger_path.write_text("\n".join(mutated) + "\n", encoding="utf-8")

                ver = verify_ledger_and_files(
                    ledger_path=ledger_path,
                    key_path=key_path,
                    ring_dirs=(edge_ring,),
                )
                self.assertFalse(ver["passed"], ver)
                errs = [e["err"] for e in ver["errors"]]
                self.assertIn("file_size_mismatch", errs)

    def test_rollover_checkpoint_validation_and_recovery_fail_closed_on_non_ascii(
        self,
    ) -> None:
        # Seal 2 segments first, then archive the active ledger to simulate an interrupted rollover
        partial_db = self.root / "partial_rf.db"
        partial_ring = self.root / "partial_ring"
        _create_rfdb_with_segments(partial_db, partial_ring, count=2)
        seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=partial_db,
            ring_dirs=(partial_ring,),
            hwrng_path=self.hwrng,
        )
        db_path = self.out_dir / "vault_ledger.db"
        ledger_path = self.out_dir / "vault_ledger.jsonl"
        export_ledger_to_jsonl(db_path, ledger_path)
        for p in (db_path, *sqlite_sidecar_paths(db_path)):
            if p.exists() or p.is_symlink():
                p.unlink()
        key_path = self.out_dir / "vault_key.json"
        key_bytes, key_meta = anchor_or_load_signing_key(
            key_path=key_path, hwrng_path=self.hwrng
        )
        key_id = str(key_meta["key_id"])

        archive_path = self.out_dir / "vault_ledger.000001.jsonl"
        os.replace(str(ledger_path), str(archive_path))
        archived_rows = [
            json.loads(line)
            for line in archive_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        last_seq = int(archived_rows[-1]["seq"])
        last_chain_hash = str(archived_rows[-1]["chain_hash"])

        ckpt_core = {
            "row_type": CHECKPOINT_ROW_TYPE,
            "seq": last_seq + 1,
            "prev_epoch_file": archive_path.name,
            "prev_epoch_seq": last_seq,
            "prev_chain_hash": last_chain_hash,
            "ts": "2026-12-23T00:00:00+00:00",
            "hwrng_nonce": "ab" * 16,
            "key_id": key_id,
            "algorithm": "HMAC-SHA256",
        }
        valid_chain = compute_chain_hash(ckpt_core)
        valid_sig = compute_entry_signature(key_bytes, ckpt_core, valid_chain)

        staging_path = _rollover_staging_path(ledger_path)
        for label, field, bad_val in (
            ("non_ascii_chain_hash", "chain_hash", "caf\u00e9" + "0" * 60),
            ("non_ascii_signature", "signature", "caf\u00e9" + "0" * 60),
            ("none_chain_hash", "chain_hash", None),
            ("none_signature", "signature", None),
        ):
            with self.subTest(case=label):
                if ledger_path.exists():
                    ledger_path.unlink()
                bad_ckpt = dict(ckpt_core)
                bad_ckpt["chain_hash"] = valid_chain
                bad_ckpt["signature"] = valid_sig
                bad_ckpt[field] = bad_val
                staging_path.write_text(
                    json.dumps(bad_ckpt, sort_keys=True, separators=(",", ":")) + "\n",
                    encoding="utf-8",
                )

                validated = _validate_staged_checkpoint(
                    staging_path=staging_path,
                    expected_prev_file=archive_path.name,
                    expected_prev_seq=last_seq,
                    expected_prev_chain_hash=last_chain_hash,
                    key_bytes=key_bytes,
                    key_id=key_id,
                )
                self.assertIsNone(validated)

                new_seq, new_hash = _recover_incomplete_rollover(
                    ledger_path=ledger_path,
                    last_seq=last_seq,
                    prev_chain_hash=last_chain_hash,
                    key_bytes=key_bytes,
                    key_id=key_id,
                    hwrng_path=self.hwrng,
                    hwrng_timeout_sec=2.0,
                )
                self.assertEqual(new_seq, last_seq + 1)
                self.assertTrue(new_hash.isascii())
                self.assertFalse(staging_path.exists())
                self.assertTrue(ledger_path.is_file())

                ver = verify_ledger_and_files(
                    ledger_path=ledger_path,
                    key_path=key_path,
                    ring_dirs=(partial_ring,),
                )
                self.assertTrue(ver["passed"], ver)
                self.assertEqual(ver["verified_checkpoints"], 1)

    def _build_signed_segment_row(
        self,
        *,
        seq: int,
        file_name: str,
        size: int,
        sha256_hex: str,
        prev_chain_hash: str,
        key_bytes: bytes,
        key_id: str,
        nonce_seed: int,
    ) -> dict[str, object]:
        entry_core: dict[str, object] = {
            "seq": seq,
            "file_name": file_name,
            "size": size,
            "sha256": sha256_hex,
            "prev_chain_hash": prev_chain_hash,
            "ts": f"2026-01-01T00:00:{seq:02d}Z",
            "hwrng_nonce": f"{nonce_seed:032x}",
            "key_id": key_id,
            "algorithm": "HMAC-SHA256",
        }
        chain_hash = compute_chain_hash(entry_core)
        sig = compute_entry_signature(key_bytes, entry_core, chain_hash)
        row = dict(entry_core)
        row["chain_hash"] = chain_hash
        row["signature"] = sig
        return row

    def test_duplicate_file_name_single_epoch_rejected_by_verify_gates_and_seal(
        self,
    ) -> None:
        from deck.lab.vault_sentinel import LEDGER_GENESIS_HASH

        dup_out = self.root / "dup_single_out"
        dup_out.mkdir()
        key_path = dup_out / "vault_key.json"
        ledger_path = dup_out / "vault_ledger.jsonl"

        key_bytes, key_meta = anchor_or_load_signing_key(
            key_path=key_path,
            hwrng_path=self.hwrng,
            allow_create=True,
        )
        key_id = str(key_meta["key_id"])

        fname, fpath, digest = self.segments[0]
        fsize = fpath.stat().st_size

        prev = LEDGER_GENESIS_HASH
        for seq in range(1, 6):
            row = self._build_signed_segment_row(
                seq=seq,
                file_name=fname,
                size=fsize,
                sha256_hex=digest,
                prev_chain_hash=prev,
                key_bytes=key_bytes,
                key_id=key_id,
                nonce_seed=0x1000 + seq,
            )
            append_jsonl_durable(ledger_path, row)
            prev = str(row["chain_hash"])

        ver = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir,),
            check_files=True,
        )
        self.assertFalse(ver["passed"], ver)
        self.assertEqual(ver["verified_count"], 1)
        dup_name_errs = [e for e in ver["errors"] if e["err"] == "duplicate_file_name"]
        self.assertEqual(len(dup_name_errs), 4)
        self.assertEqual([e["line"] for e in dup_name_errs], [2, 3, 4, 5])

        ver_no_files = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir,),
            check_files=False,
        )
        self.assertFalse(ver_no_files["passed"], ver_no_files)
        self.assertEqual(ver_no_files["verified_count"], 1)
        self.assertEqual(
            [e["err"] for e in ver_no_files["errors"]],
            ["duplicate_file_name"] * 4,
        )

        tamper = run_tamper_detection_check(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir,),
            out_dir=dup_out,
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertFalse(tamper["passed"], tamper)
        self.assertEqual(tamper["reason"], "baseline_verification_failed")

        write_json_atomic(
            dup_out / "latest_probe.json",
            {
                "preflight": {
                    "hwrng": {"live_read_ok": True},
                    "debugfs": {"state": "DEBUGFS_READY"},
                    "ring_manifest": {"accessible": True},
                }
            },
        )
        g1 = evaluate_gate_1(
            dup_out,
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertEqual(g1["status"], "FAIL", g1)

        g3 = evaluate_gate_3(
            dup_out,
            ring_dirs=(self.ring_dir,),
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertEqual(g3["status"], "FAIL", g3)
        self.assertEqual(g3["verified_count"], 1)

        seal_res = seal_ring_manifest(
            out_dir=dup_out,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(seal_res["state"], STATE_DEGRADED_LEDGER_CORRUPT, seal_res)
        self.assertEqual(seal_res["error"]["err"], "duplicate_file_name")

    def test_duplicate_file_name_across_epochs_rejected(self) -> None:
        from deck.lab.vault_sentinel import LEDGER_GENESIS_HASH

        dup_out = self.root / "dup_multi_epoch_out"
        dup_out.mkdir()
        key_path = dup_out / "vault_key.json"
        epoch1_path = dup_out / "vault_ledger.000001.jsonl"
        ledger_path = dup_out / "vault_ledger.jsonl"

        key_bytes, key_meta = anchor_or_load_signing_key(
            key_path=key_path,
            hwrng_path=self.hwrng,
            allow_create=True,
        )
        key_id = str(key_meta["key_id"])

        fname1, fpath1, digest1 = self.segments[0]
        fname2, fpath2, digest2 = self.segments[1]

        row1 = self._build_signed_segment_row(
            seq=1,
            file_name=fname1,
            size=fpath1.stat().st_size,
            sha256_hex=digest1,
            prev_chain_hash=LEDGER_GENESIS_HASH,
            key_bytes=key_bytes,
            key_id=key_id,
            nonce_seed=0x2001,
        )
        append_jsonl_durable(epoch1_path, row1)

        row2 = self._build_signed_segment_row(
            seq=2,
            file_name=fname2,
            size=fpath2.stat().st_size,
            sha256_hex=digest2,
            prev_chain_hash=str(row1["chain_hash"]),
            key_bytes=key_bytes,
            key_id=key_id,
            nonce_seed=0x2002,
        )
        append_jsonl_durable(epoch1_path, row2)

        ckpt_core: dict[str, object] = {
            "row_type": CHECKPOINT_ROW_TYPE,
            "seq": 3,
            "prev_epoch_file": epoch1_path.name,
            "prev_epoch_seq": 2,
            "prev_chain_hash": str(row2["chain_hash"]),
            "ts": "2026-01-01T00:00:03Z",
            "hwrng_nonce": f"{0x2003:032x}",
            "key_id": key_id,
            "algorithm": "HMAC-SHA256",
        }
        ckpt_chain = compute_chain_hash(ckpt_core)
        ckpt_sig = compute_entry_signature(key_bytes, ckpt_core, ckpt_chain)
        ckpt_row = dict(ckpt_core)
        ckpt_row["chain_hash"] = ckpt_chain
        ckpt_row["signature"] = ckpt_sig
        append_jsonl_durable(ledger_path, ckpt_row)

        # Duplicate fname1 in second epoch
        row4 = self._build_signed_segment_row(
            seq=4,
            file_name=fname1,
            size=fpath1.stat().st_size,
            sha256_hex=digest1,
            prev_chain_hash=ckpt_chain,
            key_bytes=key_bytes,
            key_id=key_id,
            nonce_seed=0x2004,
        )
        append_jsonl_durable(ledger_path, row4)

        ver = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir,),
            check_files=True,
        )
        self.assertFalse(ver["passed"], ver)
        self.assertEqual(ver["verified_count"], 2)
        self.assertEqual(ver["verified_checkpoints"], 1)
        self.assertTrue(
            any(
                e["err"] == "duplicate_file_name"
                and e["file"] == ledger_path.name
                and e["line"] == 2
                for e in ver["errors"]
            ),
            ver["errors"],
        )

        ver_no_files = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir,),
            check_files=False,
        )
        self.assertFalse(ver_no_files["passed"], ver_no_files)
        self.assertEqual(
            [e["err"] for e in ver_no_files["errors"]],
            ["duplicate_file_name"],
        )

        seal_res = seal_ring_manifest(
            out_dir=dup_out,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(seal_res["state"], STATE_DEGRADED_LEDGER_CORRUPT, seal_res)
        self.assertEqual(seal_res["error"]["err"], "duplicate_file_name")

    def test_usb_path_alias_rejected_while_distinct_colliding_files_pass(self) -> None:
        from deck.lab.vault_sentinel import LEDGER_GENESIS_HASH

        usb_ring = self.root / "usb_ring"
        usb_ring.mkdir()

        usb_only_name = "usb_alias_target.dlf"
        usb_only_payload = b"SINGLE-PHYSICAL-USB-RING-SEGMENT-PAYLOAD"
        (usb_ring / usb_only_name).write_bytes(usb_only_payload)
        usb_only_sha = hashlib.sha256(usb_only_payload).hexdigest()

        shared_name = "colliding_dual.dlf"
        local_payload = b"LOCAL-RING-DISTINCT-PAYLOAD"
        usb_payload = b"USB-RING-DISTINCT-PAYLOAD!!"
        (self.ring_dir / shared_name).write_bytes(local_payload)
        (usb_ring / shared_name).write_bytes(usb_payload)
        local_sha = hashlib.sha256(local_payload).hexdigest()
        usb_sha = hashlib.sha256(usb_payload).hexdigest()

        # hash_confined_ring_file returns identical resolved_path for bare & usb__ alias,
        # and distinct resolved_path for colliding local vs USB files.
        h_bare = hash_confined_ring_file(usb_only_name, ring_dirs=(self.ring_dir, usb_ring))
        h_pref = hash_confined_ring_file("usb__" + usb_only_name, ring_dirs=(self.ring_dir, usb_ring))
        self.assertTrue(h_bare["ok"])
        self.assertTrue(h_pref["ok"])
        self.assertEqual(h_bare["resolved_path"], h_pref["resolved_path"])

        h_local = hash_confined_ring_file(shared_name, ring_dirs=(self.ring_dir, usb_ring))
        h_usb = hash_confined_ring_file("usb__" + shared_name, ring_dirs=(self.ring_dir, usb_ring))
        self.assertTrue(h_local["ok"])
        self.assertTrue(h_usb["ok"])
        self.assertNotEqual(h_local["resolved_path"], h_usb["resolved_path"])

        # 1. Forged ledger with bare + usb__ rows pointing to the same usb_ring file must fail
        alias_out = self.root / "alias_verify_out"
        alias_out.mkdir()
        key_path = alias_out / "vault_key.json"
        ledger_path = alias_out / "vault_ledger.jsonl"
        key_bytes, key_meta = anchor_or_load_signing_key(
            key_path=key_path,
            hwrng_path=self.hwrng,
            allow_create=True,
        )
        key_id = str(key_meta["key_id"])

        row1 = self._build_signed_segment_row(
            seq=1,
            file_name=usb_only_name,
            size=len(usb_only_payload),
            sha256_hex=usb_only_sha,
            prev_chain_hash=LEDGER_GENESIS_HASH,
            key_bytes=key_bytes,
            key_id=key_id,
            nonce_seed=0x3001,
        )
        row2 = self._build_signed_segment_row(
            seq=2,
            file_name="usb__" + usb_only_name,
            size=len(usb_only_payload),
            sha256_hex=usb_only_sha,
            prev_chain_hash=str(row1["chain_hash"]),
            key_bytes=key_bytes,
            key_id=key_id,
            nonce_seed=0x3002,
        )
        append_jsonl_durable(ledger_path, row1)
        append_jsonl_durable(ledger_path, row2)

        ver = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir, usb_ring),
            check_files=True,
        )
        self.assertFalse(ver["passed"], ver)
        self.assertEqual(ver["verified_count"], 1)
        self.assertEqual(
            [e["err"] for e in ver["errors"]],
            ["duplicate_resolved_path"],
        )
        self.assertEqual(ver["errors"][0]["line"], 2)

        tamper = run_tamper_detection_check(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir, usb_ring),
            out_dir=alias_out,
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertFalse(tamper["passed"], tamper)

        g3 = evaluate_gate_3(
            alias_out,
            ring_dirs=(self.ring_dir, usb_ring),
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertEqual(g3["status"], "FAIL", g3)

        # 2. seal_ring_manifest skips aliased physical file in the same run,
        # while sealing distinct colliding local and USB files cleanly.
        alias_db = self.root / "alias_rf.db"
        conn = sqlite3.connect(str(alias_db))
        try:
            conn.execute(
                "CREATE TABLE ring_manifest(path TEXT PRIMARY KEY, size INTEGER, sha TEXT, ts REAL)"
            )
            conn.execute(
                "INSERT INTO ring_manifest VALUES(?,?,?,?)",
                (usb_only_name, len(usb_only_payload), usb_only_sha[:32], 1700000101.0),
            )
            conn.execute(
                "INSERT INTO ring_manifest VALUES(?,?,?,?)",
                ("usb__" + usb_only_name, len(usb_only_payload), usb_only_sha[:32], 1700000102.0),
            )
            conn.execute(
                "INSERT INTO ring_manifest VALUES(?,?,?,?)",
                (shared_name, len(local_payload), local_sha[:32], 1700000103.0),
            )
            conn.execute(
                "INSERT INTO ring_manifest VALUES(?,?,?,?)",
                ("usb__" + shared_name, len(usb_payload), usb_sha[:32], 1700000104.0),
            )
            conn.commit()
        finally:
            conn.close()

        seal_out = self.root / "alias_seal_out"
        seal_res = seal_ring_manifest(
            out_dir=seal_out,
            rfdb_path=alias_db,
            ring_dirs=(self.ring_dir, usb_ring),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(seal_res["state"], STATE_LIVE_VAULT_SEALED, seal_res)
        self.assertEqual(seal_res["sealed_new"], 3)
        self.assertEqual(
            seal_res["skipped"],
            [{"file_name": "usb__" + usb_only_name, "reason": "duplicate_resolved_path"}],
        )

        ver_sealed = verify_ledger_and_files(
            ledger_path=seal_out / "vault_ledger.db",
            key_path=seal_out / "vault_key.json",
            ring_dirs=(self.ring_dir, usb_ring),
        )
        self.assertTrue(ver_sealed["passed"], ver_sealed)
        self.assertEqual(ver_sealed["verified_count"], 3)
        self.assertEqual(ver_sealed["errors"], [])

        # 3. Cross-run alias: re-running seal_ring_manifest still skips the usb__ alias
        seal_res2 = seal_ring_manifest(
            out_dir=seal_out,
            rfdb_path=alias_db,
            ring_dirs=(self.ring_dir, usb_ring),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(seal_res2["state"], STATE_LIVE_VAULT_SEALED, seal_res2)
        self.assertEqual(seal_res2["sealed_new"], 0)
        self.assertEqual(seal_res2["total_sealed"], 3)
        self.assertEqual(
            seal_res2["skipped"],
            [{"file_name": "usb__" + usb_only_name, "reason": "duplicate_resolved_path"}],
        )

    def test_hardlinked_ring_segments_rejected_by_sealer_verifier_and_gate_3(
        self,
    ) -> None:
        from deck.lab.vault_sentinel import LEDGER_GENESIS_HASH

        hl_ring = self.root / "hl_ring"
        hl_ring.mkdir()
        payload = b"SINGLE-PHYSICAL-SEGMENT-PAYLOAD-FOR-HARDLINKS"
        payload_sha = hashlib.sha256(payload).hexdigest()

        base_name = "hardlink_00.dlf"
        base_path = hl_ring / base_name
        base_path.write_bytes(payload)
        names = [base_name]
        for idx in range(1, 5):
            link_name = f"hardlink_{idx:02d}.dlf"
            os.link(base_path, hl_ring / link_name)
            names.append(link_name)

        # hash_confined_ring_file exposes distinct resolved_path but identical file_id
        h0 = hash_confined_ring_file(names[0], ring_dirs=(hl_ring,))
        h1 = hash_confined_ring_file(names[1], ring_dirs=(hl_ring,))
        self.assertTrue(h0["ok"])
        self.assertTrue(h1["ok"])
        self.assertNotEqual(h0["resolved_path"], h1["resolved_path"])
        self.assertEqual(h0["file_id"], h1["file_id"])

        # 1. seal_ring_manifest seals only 1 physical file and skips 4 hardlinks with duplicate_inode
        hl_db = self.root / "hl_rf.db"
        conn = sqlite3.connect(str(hl_db))
        try:
            conn.execute(
                "CREATE TABLE ring_manifest(path TEXT PRIMARY KEY, size INTEGER, sha TEXT, ts REAL)"
            )
            for idx, fname in enumerate(names):
                conn.execute(
                    "INSERT INTO ring_manifest VALUES(?,?,?,?)",
                    (fname, len(payload), payload_sha[:32], 1700000200.0 + idx),
                )
            conn.commit()
        finally:
            conn.close()

        seal_out = self.root / "hl_seal_out"
        seal_res = seal_ring_manifest(
            out_dir=seal_out,
            rfdb_path=hl_db,
            ring_dirs=(hl_ring,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(seal_res["state"], STATE_LIVE_VAULT_SEALED, seal_res)
        self.assertEqual(seal_res["sealed_new"], 1)
        self.assertEqual(seal_res["total_sealed"], 1)
        self.assertEqual(
            seal_res["skipped"],
            [{"file_name": n, "reason": "duplicate_inode"} for n in names[1:]],
        )

        # Cross-run re-seal continues skipping hardlinks with duplicate_inode
        seal_res2 = seal_ring_manifest(
            out_dir=seal_out,
            rfdb_path=hl_db,
            ring_dirs=(hl_ring,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(seal_res2["state"], STATE_LIVE_VAULT_SEALED, seal_res2)
        self.assertEqual(seal_res2["sealed_new"], 0)
        self.assertEqual(seal_res2["total_sealed"], 1)
        self.assertEqual(
            seal_res2["skipped"],
            [{"file_name": n, "reason": "duplicate_inode"} for n in names[1:]],
        )

        g3_sealed = evaluate_gate_3(
            seal_out,
            ring_dirs=(hl_ring,),
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertEqual(g3_sealed["status"], "FAIL", g3_sealed)
        self.assertEqual(g3_sealed["verified_count"], 1)

        # 2. Forged ledger with 5 signed hardlink rows fails offline verify and Gate 3
        forged_out = self.root / "hl_forged_out"
        forged_out.mkdir()
        key_path = forged_out / "vault_key.json"
        ledger_path = forged_out / "vault_ledger.jsonl"
        key_bytes, key_meta = anchor_or_load_signing_key(
            key_path=key_path,
            hwrng_path=self.hwrng,
            allow_create=True,
        )
        key_id = str(key_meta["key_id"])

        prev_hash = LEDGER_GENESIS_HASH
        for idx, fname in enumerate(names, start=1):
            row = self._build_signed_segment_row(
                seq=idx,
                file_name=fname,
                size=len(payload),
                sha256_hex=payload_sha,
                prev_chain_hash=prev_hash,
                key_bytes=key_bytes,
                key_id=key_id,
                nonce_seed=0x4000 + idx,
            )
            append_jsonl_durable(ledger_path, row)
            prev_hash = str(row["chain_hash"])

        ver = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(hl_ring,),
            check_files=True,
        )
        self.assertFalse(ver["passed"], ver)
        self.assertEqual(ver["verified_count"], 1)
        self.assertEqual(ver["live_verified_count"], 1)
        self.assertEqual(
            [e["err"] for e in ver["errors"]],
            ["duplicate_inode"] * 4,
        )
        self.assertEqual([e["line"] for e in ver["errors"]], [2, 3, 4, 5])

        g3_forged = evaluate_gate_3(
            forged_out,
            ring_dirs=(hl_ring,),
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertEqual(g3_forged["status"], "FAIL", g3_forged)
        self.assertEqual(g3_forged["verified_count"], 1)

        # Metadata-only verification (check_files=False) does not inspect file_id
        ver_meta = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(hl_ring,),
            check_files=False,
        )
        self.assertTrue(ver_meta["passed"], ver_meta)
        self.assertEqual(ver_meta["verified_count"], 5)

    def test_hash_confined_ring_file_rejects_fifo_nonblocking(self) -> None:
        fifo_name = "blocking_pipe.dlf"
        fifo_path = self.ring_dir / fifo_name
        os.mkfifo(fifo_path)

        # Direct call rejects FIFO via lstat without blocking
        res = hash_confined_ring_file(fifo_name, ring_dirs=(self.ring_dir,))
        self.assertFalse(res["ok"], res)
        self.assertEqual(res["err"], "invalid_path")

        # Simulated TOCTOU where _locate_confined_ring_file returns the FIFO path:
        # os.open uses O_NONBLOCK so it does not hang waiting for a writer
        fake_located = {
            "ok": True,
            "name": fifo_name,
            "resolved_path": str(fifo_path),
            "ring_dir": str(self.ring_dir.resolve()),
            "file_id": (0, 0),
        }
        with mock.patch(
            "deck.lab.vault_sentinel.vault_ledger._locate_confined_ring_file",
            return_value=fake_located,
        ):
            res_toctou = hash_confined_ring_file(fifo_name, ring_dirs=(self.ring_dir,))
        self.assertFalse(res_toctou["ok"], res_toctou)
        self.assertEqual(res_toctou["err"], "invalid_path")

        # EISDIR and ENXIO from os.open map to invalid_path
        for err_no in (errno.EISDIR, errno.ENXIO):
            with mock.patch(
                "deck.lab.vault_sentinel.vault_ledger.os.open",
                side_effect=OSError(err_no, "non-regular"),
            ):
                res_err = hash_confined_ring_file(
                    self.segments[0][0],
                    ring_dirs=(self.ring_dir,),
                )
            self.assertFalse(res_err["ok"], res_err)
            self.assertEqual(res_err["err"], "invalid_path")

    def test_discover_and_verify_reject_non_regular_archived_and_active_epochs(
        self,
    ) -> None:
        res = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
            max_epoch_bytes=600,
        )
        self.assertEqual(res["state"], STATE_LIVE_VAULT_SEALED, res)
        db_path = self.out_dir / "vault_ledger.db"
        ledger_path = self.out_dir / "vault_ledger.jsonl"
        export_ledger_to_jsonl(db_path, ledger_path, multi_epoch=True)
        db_path.unlink()
        key_path = self.out_dir / "vault_key.json"

        # 1. Non-regular FIFO archived epoch entry is surfaced and rejected
        fifo_epoch = self.out_dir / "vault_ledger.000098.jsonl"
        os.mkfifo(fifo_epoch)
        epochs_found, symlinks_found = discover_ledger_epochs_strict(ledger_path)
        self.assertIn(fifo_epoch, epochs_found)
        self.assertNotIn(fifo_epoch, symlinks_found)

        ver_fifo = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir,),
        )
        self.assertFalse(ver_fifo["passed"], ver_fifo)
        self.assertIn("invalid_ledger_file", [e["err"] for e in ver_fifo["errors"]])

        seal_fifo = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(seal_fifo["state"], STATE_DEGRADED_LEDGER_CORRUPT, seal_fifo)
        self.assertEqual(seal_fifo["error"]["err"], "invalid_ledger_file")
        fifo_epoch.unlink()

        # 2. Directory archived epoch entry is surfaced and rejected
        dir_epoch = self.out_dir / "vault_ledger.000099.jsonl"
        dir_epoch.mkdir()
        epochs_found, symlinks_found = discover_ledger_epochs_strict(ledger_path)
        self.assertIn(dir_epoch, epochs_found)
        self.assertNotIn(dir_epoch, symlinks_found)

        ver_dir = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir,),
        )
        self.assertFalse(ver_dir["passed"], ver_dir)
        self.assertIn("invalid_ledger_file", [e["err"] for e in ver_dir["errors"]])
        dir_epoch.rmdir()

        # 3. Non-regular active ledger path (FIFO and directory) is surfaced and rejected
        active_backup = self.root / "active_ledger_backup.jsonl"
        active_backup.write_bytes(ledger_path.read_bytes())
        ledger_path.unlink()
        os.mkfifo(ledger_path)

        epochs_found, symlinks_found = discover_ledger_epochs_strict(ledger_path)
        self.assertIn(ledger_path, epochs_found)
        self.assertNotIn(ledger_path, symlinks_found)
        ver_active_fifo = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir,),
        )
        self.assertFalse(ver_active_fifo["passed"], ver_active_fifo)
        self.assertIn("invalid_ledger_file", [e["err"] for e in ver_active_fifo["errors"]])

        ledger_path.unlink()
        ledger_path.mkdir()
        epochs_found, symlinks_found = discover_ledger_epochs_strict(ledger_path)
        self.assertIn(ledger_path, epochs_found)
        ver_active_dir = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir,),
        )
        self.assertFalse(ver_active_dir["passed"], ver_active_dir)
        self.assertIn("invalid_ledger_file", [e["err"] for e in ver_active_dir["errors"]])
        ledger_path.rmdir()
        ledger_path.write_bytes(active_backup.read_bytes())


class TestTracepointSentinelAndRotation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="vault_sentinel_tp_")
        self.root = Path(self.tmp.name)
        self.out_dir = self.root / "out"
        self.tracing = _create_fake_tracing_dir(self.root)
        self.sys_root = _create_fake_sysfs(self.root / "sys")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_missing_debugfs_degrades_to_standby_no_debugfs(self) -> None:
        sentinel = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.root / "missing_tracing",
            sys_root=self.sys_root,
        )
        report = sentinel.run(duration_seconds=0.1, install_signals=False)
        self.assertEqual(report["state"], STATE_STANDBY_NO_DEBUGFS)
        self.assertEqual(report["synthetic_records"], 0)
        self.assertEqual(report["enabled_after_teardown"], 0)

    def test_sentinel_detects_anomaly_captures_freq_and_tears_down_cleanly(
        self,
    ) -> None:
        trace_file = self.tracing / "trace"
        detector = RollingRateDetector(
            window_size=10,
            min_warmup=2,
            z_threshold=2.0,
            min_anomaly_rate_hz=10.0,
        )
        # Prime baseline with low normal rates
        self.assertIsNone(detector.observe("irq_handler_entry", 2.0))
        self.assertIsNone(detector.observe("irq_handler_entry", 2.0))

        # Inject a burst of irq_handler_entry events into simulated trace buffer
        burst = (
            "\n".join(
                f"  kworker/0:1-12 [000] d.h1 100.000{i:03d}: irq_handler_entry: irq=42 name=msm_smd"
                for i in range(40)
            )
            + "\n"
        )
        trace_file.write_text(burst, encoding="ascii")

        sentinel = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
            poll_interval=0.05,
            detector=detector,
        )
        report = sentinel.run(duration_seconds=0.12, install_signals=False)
        self.assertEqual(report["state"], STATE_LIVE_SENTINEL)
        self.assertEqual(report["enabled_after_teardown"], 0)
        self.assertGreaterEqual(report["anomalies_detected"], 1)
        self.assertEqual(report["synthetic_records"], 0)

        # Verify every curated enable file was restored to "0"
        for subsys, ev_names in CURATED_TRACEPOINTS.items():
            for ev in ev_names:
                val = (
                    (self.tracing / "events" / subsys / ev / "enable")
                    .read_text(encoding="ascii")
                    .strip()
                )
                self.assertEqual(val, "0", f"{subsys}/{ev} still enabled!")

        # Verify anomaly record includes cpufreq and devfreq snapshots
        anomalies = [
            json.loads(line)
            for line in (self.out_dir / "anomalies.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
            if line.strip()
        ]
        self.assertGreaterEqual(len(anomalies), 1)
        self.assertEqual(anomalies[0]["anomaly"]["event"], "irq_handler_entry")
        self.assertTrue(anomalies[0]["cpufreq"]["available"])
        self.assertTrue(anomalies[0]["devfreq"]["available"])

    def test_rolling_rate_detector_sustained_multi_poll_spikes_do_not_blind_detector(
        self,
    ) -> None:
        for spike_rate in (100.0, 100000.0):
            detector = RollingRateDetector(
                window_size=30,
                min_warmup=3,
                z_threshold=3.0,
                min_anomaly_rate_hz=5.0,
                rebaseline_after=30,
            )
            for _ in range(30):
                self.assertIsNone(detector.observe("irq_handler_entry", 2.0))

            # Every sustained spike poll up to rebaseline_after must alert
            # against the unpoisoned 2.0 Hz baseline (no poll-4 blinding).
            for poll in range(1, 16):
                hit = detector.observe("irq_handler_entry", spike_rate)
                self.assertIsNotNone(
                    hit, f"Missed sustained spike at rate={spike_rate} poll={poll}"
                )
                assert hit is not None
                self.assertEqual(hit["baseline_mean_hz"], 2.0)
                self.assertEqual(hit["baseline_std_hz"], 0.0)

    def test_rolling_rate_detector_post_warmup_poll2_detection(self) -> None:
        detector = RollingRateDetector(
            window_size=30,
            min_warmup=3,
            z_threshold=3.0,
            min_anomaly_rate_hz=5.0,
        )
        for _ in range(3):
            self.assertIsNone(detector.observe("sched_switch", 1.0))

        # Immediately after min_warmup=3, poll 1, poll 2, and poll 3 must all alert.
        for poll in range(1, 6):
            hit = detector.observe("sched_switch", 50.0)
            self.assertIsNotNone(hit, f"Missed post-warmup spike on poll {poll}")
            assert hit is not None
            self.assertEqual(hit["baseline_mean_hz"], 1.0)

    def test_rolling_rate_detector_single_burst_does_not_mask_followup_bursts(
        self,
    ) -> None:
        detector = RollingRateDetector(
            window_size=30,
            min_warmup=3,
            z_threshold=3.0,
            min_anomaly_rate_hz=5.0,
        )
        for _ in range(30):
            self.assertIsNone(detector.observe("netif_rx", 2.0))

        # Inject a single massive burst; it must not poison the baseline.
        first = detector.observe("netif_rx", 10000.0)
        self.assertIsNotNone(first)

        # Across the next 29 polls, moderate bursts interspersed with normal
        # traffic must continue to trigger alerts without being masked.
        for i in range(29):
            if i % 5 == 0:
                followup = detector.observe("netif_rx", 20.0)
                self.assertIsNotNone(
                    followup, f"Follow-up burst masked on post-burst poll {i + 1}"
                )
            else:
                self.assertIsNone(detector.observe("netif_rx", 2.0))

    def test_rolling_rate_detector_bounded_regime_shift_rebaselining_and_reset(
        self,
    ) -> None:
        # Small rebaseline_after is clamped to min_warmup.
        clamped = RollingRateDetector(min_warmup=4, rebaseline_after=1)
        self.assertEqual(clamped.rebaseline_after, 4)

        detector = RollingRateDetector(
            window_size=10,
            min_warmup=3,
            z_threshold=3.0,
            min_anomaly_rate_hz=5.0,
            rebaseline_after=5,
        )
        for _ in range(5):
            self.assertIsNone(detector.observe("irq_handler_entry", 2.0))

        # 4 consecutive anomalies followed by 1 normal sample must clear the
        # streak and buffer so intermittent spikes never trigger re-baselining.
        for _ in range(4):
            self.assertIsNotNone(detector.observe("irq_handler_entry", 100.0))
        self.assertIsNone(detector.observe("irq_handler_entry", 2.0))

        # Another 4 anomalies still alert against the 2.0 Hz baseline.
        for _ in range(4):
            hit = detector.observe("irq_handler_entry", 100.0)
            self.assertIsNotNone(hit)
            assert hit is not None
            self.assertEqual(hit["baseline_mean_hz"], 2.0)

        # 5th consecutive anomaly alerts on the transition poll, then re-baselines.
        transition_hit = detector.observe("irq_handler_entry", 100.0)
        self.assertIsNotNone(transition_hit)
        assert transition_hit is not None
        self.assertEqual(transition_hit["baseline_mean_hz"], 2.0)

        # Subsequent steady polls at the new 100.0 Hz regime are now normal.
        self.assertIsNone(detector.observe("irq_handler_entry", 100.0))
        self.assertIsNone(detector.observe("irq_handler_entry", 100.0))

        # A further spike above the new 100.0 Hz baseline is detected.
        higher_spike = detector.observe("irq_handler_entry", 500.0)
        self.assertIsNotNone(higher_spike)
        assert higher_spike is not None
        self.assertEqual(higher_spike["baseline_mean_hz"], 100.0)

    def test_rolling_rate_detector_rebaseline_after_none_persists_indefinitely(
        self,
    ) -> None:
        detector = RollingRateDetector(
            window_size=10,
            min_warmup=3,
            z_threshold=3.0,
            min_anomaly_rate_hz=5.0,
            rebaseline_after=None,
        )
        self.assertIsNone(detector.rebaseline_after)
        for _ in range(10):
            self.assertIsNone(detector.observe("irq_handler_entry", 2.0))

        # Sustained spikes well beyond window_size must keep alerting when
        # automatic re-baselining is disabled.
        for poll in range(1, 51):
            hit = detector.observe("irq_handler_entry", 100.0)
            self.assertIsNotNone(
                hit, f"Expected persistent anomaly with rebaseline_after=None at poll {poll}"
            )
            assert hit is not None
            self.assertEqual(hit["baseline_mean_hz"], 2.0)

    def test_sigterm_triggers_clean_tracepoint_teardown(self) -> None:
        sentinel = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
            poll_interval=0.05,
        )

        def _send_sigterm() -> None:
            time.sleep(0.1)
            os.kill(os.getpid(), signal.SIGTERM)

        t = threading.Thread(target=_send_sigterm, daemon=True)
        t.start()
        report = sentinel.run(duration_seconds=5.0, install_signals=True)
        t.join(timeout=2.0)

        self.assertEqual(report["enabled_after_teardown"], 0)
        self.assertLess(report["elapsed_sec"], 2.0)
        for subsys, ev_names in CURATED_TRACEPOINTS.items():
            for ev in ev_names:
                val = (
                    (self.tracing / "events" / subsys / ev / "enable")
                    .read_text(encoding="ascii")
                    .strip()
                )
                self.assertEqual(val, "0")

    def test_oldest_first_rotation_respects_cap_and_preserves_protected_files(
        self,
    ) -> None:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        ledger = self.out_dir / "vault_ledger.jsonl"
        ledger.write_text('{"protected":true}\n', encoding="utf-8")

        anom = self.out_dir / "anomalies.jsonl"
        for i in range(40):
            append_bounded_jsonl(
                anom,
                {"idx": i, "payload": "X" * 120},
                max_file_bytes=400,
                max_dir_bytes=1200,
            )

        self.assertTrue(ledger.is_file())
        self.assertEqual(ledger.read_text(encoding="utf-8"), '{"protected":true}\n')
        rot_total = sum(
            p.stat().st_size
            for p in self.out_dir.iterdir()
            if p.is_file() and p.name != "vault_ledger.jsonl"
        )
        self.assertLessEqual(rot_total, 1200)

    def test_append_bounded_and_durable_jsonl_reject_symlinks_and_non_regular_files(
        self,
    ) -> None:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        victim = self.out_dir / "victim_target.txt"
        victim.write_text("KEEP\n", encoding="utf-8")

        sym_bounded = self.out_dir / "anomalies.jsonl"
        os.symlink(victim, sym_bounded)
        with self.assertRaises(OSError) as ctx_sym:
            append_bounded_jsonl(
                sym_bounded,
                {"event": "must_not_follow"},
                max_file_bytes=400,
                max_dir_bytes=1200,
            )
        self.assertEqual(ctx_sym.exception.errno, errno.ELOOP)
        self.assertEqual(victim.read_text(encoding="utf-8"), "KEEP\n")

        sym_durable = self.out_dir / "vault_ledger_link.jsonl"
        os.symlink(victim, sym_durable)
        with self.assertRaises(OSError) as ctx_dur_sym:
            append_jsonl_durable(sym_durable, {"seq": 1})
        self.assertEqual(ctx_dur_sym.exception.errno, errno.ELOOP)
        self.assertEqual(victim.read_text(encoding="utf-8"), "KEEP\n")

        # Directory target fails closed with EINVAL
        dir_target = self.out_dir / "dir_events.jsonl"
        dir_target.mkdir()
        with self.assertRaises(OSError) as ctx_dir:
            append_bounded_jsonl(dir_target, {"event": "dir"})
        self.assertEqual(ctx_dir.exception.errno, errno.EINVAL)
        with self.assertRaises(OSError) as ctx_dur_dir:
            append_jsonl_durable(dir_target, {"seq": 1})
        self.assertEqual(ctx_dur_dir.exception.errno, errno.EINVAL)

        # FIFO target fails closed with EINVAL without blocking
        fifo_target = self.out_dir / "fifo_events.jsonl"
        os.mkfifo(fifo_target)
        with self.assertRaises(OSError) as ctx_fifo:
            append_bounded_jsonl(fifo_target, {"event": "fifo"})
        self.assertEqual(ctx_fifo.exception.errno, errno.EINVAL)
        with self.assertRaises(OSError) as ctx_dur_fifo:
            append_jsonl_durable(fifo_target, {"seq": 1})
        self.assertEqual(ctx_dur_fifo.exception.errno, errno.EINVAL)

        # Regular append_jsonl_durable still fsyncs per row
        durable_file = self.out_dir / "durable_ok.jsonl"
        with mock.patch("deck.lab.runtime.os.fsync", wraps=os.fsync) as mock_fsync:
            written = append_jsonl_durable(durable_file, {"seq": 1})
        self.assertGreater(written, 0)
        self.assertEqual(mock_fsync.call_count, 1)
        self.assertEqual(
            json.loads(durable_file.read_text(encoding="utf-8").strip()),
            {"seq": 1},
        )

    def test_open_regular_readonly_and_write_jsonl_durable_new_reject_fifos_and_special_files(
        self,
    ) -> None:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        victim = self.out_dir / "victim.txt"
        victim.write_text("KEEP-ME\n", encoding="utf-8")

        # Missing file preserves FileNotFoundError for open_regular_readonly
        with self.assertRaises(FileNotFoundError):
            open_regular_readonly(self.out_dir / "does_not_exist.jsonl")

        # Symlink rejected with ELOOP
        sym = self.out_dir / "link.jsonl"
        os.symlink(victim, sym)
        with self.assertRaises(OSError) as ctx_ro_sym:
            open_regular_readonly(sym)
        self.assertEqual(ctx_ro_sym.exception.errno, errno.ELOOP)
        with self.assertRaises(OSError) as ctx_wr_sym:
            write_jsonl_durable_new(sym, {"seq": 1})
        self.assertEqual(ctx_wr_sym.exception.errno, errno.ELOOP)
        self.assertEqual(victim.read_text(encoding="utf-8"), "KEEP-ME\n")

        # Directory rejected with EINVAL
        dir_target = self.out_dir / "dir_target.jsonl"
        dir_target.mkdir()
        with self.assertRaises(OSError) as ctx_ro_dir:
            open_regular_readonly(dir_target)
        self.assertEqual(ctx_ro_dir.exception.errno, errno.EINVAL)
        with self.assertRaises(OSError) as ctx_wr_dir:
            write_jsonl_durable_new(dir_target, {"seq": 1})
        self.assertEqual(ctx_wr_dir.exception.errno, errno.EINVAL)

        # FIFO rejected with EINVAL immediately without blocking
        fifo = self.out_dir / "vault_ledger.rollover.staging.jsonl"
        os.mkfifo(fifo)
        t0 = time.monotonic()
        with self.assertRaises(OSError) as ctx_ro_fifo:
            open_regular_readonly(fifo)
        self.assertEqual(ctx_ro_fifo.exception.errno, errno.EINVAL)
        with self.assertRaises(OSError) as ctx_wr_fifo:
            write_jsonl_durable_new(fifo, {"seq": 1})
        self.assertEqual(ctx_wr_fifo.exception.errno, errno.EINVAL)
        self.assertLess(time.monotonic() - t0, 1.0)

        # TOCTOU race: regular file swapped to FIFO between lstat and open
        race_ro = self.out_dir / "race_ro.jsonl"
        race_ro.write_text('{"ok":true}\n', encoding="utf-8")
        real_lstat = os.lstat
        ro_swapped = {"done": False}

        def _swap_ro_to_fifo(p: os.PathLike[str] | str) -> os.stat_result:
            st = real_lstat(p)
            if os.fspath(p) == str(race_ro) and not ro_swapped["done"]:
                ro_swapped["done"] = True
                os.unlink(race_ro)
                os.mkfifo(race_ro)
            return st

        t1 = time.monotonic()
        with mock.patch("deck.lab.vault_sentinel.io_utils.os.lstat", side_effect=_swap_ro_to_fifo):
            with self.assertRaises(OSError) as ctx_race_ro:
                open_regular_readonly(race_ro)
        self.assertEqual(ctx_race_ro.exception.errno, errno.EINVAL)
        self.assertLess(time.monotonic() - t1, 1.0)

        race_wr = self.out_dir / "race_wr.jsonl"
        race_wr.write_text('{"old":true}\n', encoding="utf-8")
        wr_swapped = {"done": False}

        def _swap_wr_to_fifo(p: os.PathLike[str] | str) -> os.stat_result:
            st = real_lstat(p)
            if os.fspath(p) == str(race_wr) and not wr_swapped["done"]:
                wr_swapped["done"] = True
                os.unlink(race_wr)
                os.mkfifo(race_wr)
            return st

        t2 = time.monotonic()
        with mock.patch("deck.lab.vault_sentinel.io_utils.os.lstat", side_effect=_swap_wr_to_fifo):
            with self.assertRaises(OSError) as ctx_race_wr:
                write_jsonl_durable_new(race_wr, {"new": True})
        self.assertEqual(ctx_race_wr.exception.errno, errno.EINVAL)
        self.assertLess(time.monotonic() - t2, 1.0)

        # Regular file creation, replacement, fsync, and readonly open still work
        reg = self.out_dir / "nested" / "regular.jsonl"
        with mock.patch("deck.lab.vault_sentinel.io_utils.os.fsync", wraps=os.fsync) as mock_fsync:
            written = write_jsonl_durable_new(reg, {"seq": 42, "msg": "ok"})
        self.assertGreater(written, 0)
        self.assertEqual(mock_fsync.call_count, 1)
        with open_regular_readonly(reg) as fh:
            self.assertEqual(json.loads(fh.read().strip()), {"seq": 42, "msg": "ok"})

    def test_enforce_out_cap_resists_symlink_and_fifo_swap_on_keep_file(
        self,
    ) -> None:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        external_victim = self.root / "external_victim.txt"
        external_payload = b"V" * 420
        external_victim.write_bytes(external_payload)

        # 1. Symlink swap on keep_file between lstat scan and truncation must not truncate victim
        keep_path = self.out_dir / "anomalies.jsonl"
        keep_path.write_bytes(b"A" * 500)
        real_lstat = os.lstat
        swapped = {"done": False}

        def _swap_keep_to_symlink(p: os.PathLike[str] | str) -> os.stat_result:
            st = real_lstat(p)
            if os.fspath(p) == str(keep_path) and not swapped["done"]:
                swapped["done"] = True
                os.unlink(keep_path)
                os.symlink(external_victim, keep_path)
            return st

        with mock.patch("deck.lab.vault_sentinel.io_utils.os.lstat", side_effect=_swap_keep_to_symlink):
            removed_sym = enforce_out_cap(
                self.out_dir, max_bytes=100, keep_file=keep_path.name
            )
        self.assertEqual(removed_sym, [])
        self.assertEqual(external_victim.read_bytes(), external_payload)
        keep_path.unlink()

        # 2. FIFO swap on keep_file between lstat scan and truncation must fail fast without hanging
        keep_path.write_bytes(b"B" * 500)
        fifo_swapped = {"done": False}

        def _swap_keep_to_fifo(p: os.PathLike[str] | str) -> os.stat_result:
            st = real_lstat(p)
            if os.fspath(p) == str(keep_path) and not fifo_swapped["done"]:
                fifo_swapped["done"] = True
                os.unlink(keep_path)
                os.mkfifo(keep_path)
            return st

        t0 = time.monotonic()
        with mock.patch("deck.lab.vault_sentinel.io_utils.os.lstat", side_effect=_swap_keep_to_fifo):
            removed_fifo = enforce_out_cap(
                self.out_dir, max_bytes=100, keep_file=keep_path.name
            )
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertEqual(removed_fifo, [])
        keep_path.unlink()

        # 3. Normal regular keep_file is still truncated via descriptor when over cap
        keep_path.write_bytes(b"C" * 500)
        removed_ok = enforce_out_cap(
            self.out_dir, max_bytes=100, keep_file=keep_path.name
        )
        self.assertEqual(removed_ok, ["anomalies.jsonl:truncated"])
        self.assertEqual(keep_path.stat().st_size, 0)
        self.assertEqual(external_victim.read_bytes(), external_payload)

    def test_enforce_out_cap_protects_active_and_archived_ledger_epochs(
        self,
    ) -> None:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        active = self.out_dir / "vault_ledger.jsonl"
        epoch1 = self.out_dir / "vault_ledger.000001.jsonl"
        epoch2 = self.out_dir / "vault_ledger.000002.jsonl"
        active.write_text('{"seq":3}\n' * 20, encoding="utf-8")
        epoch1.write_text('{"seq":1}\n' * 20, encoding="utf-8")
        epoch2.write_text('{"seq":2}\n' * 20, encoding="utf-8")

        rot1 = self.out_dir / "anomalies.jsonl.1000.rot"
        rot2 = self.out_dir / "anomalies.jsonl"
        rot1.write_text("A" * 500, encoding="utf-8")
        rot2.write_text("B" * 500, encoding="utf-8")

        removed = enforce_out_cap(self.out_dir, max_bytes=1)
        self.assertIn("anomalies.jsonl.1000.rot", removed)
        self.assertIn("anomalies.jsonl", removed)
        self.assertTrue(active.is_file())
        self.assertTrue(epoch1.is_file())
        self.assertTrue(epoch2.is_file())
        self.assertEqual(active.read_text(encoding="utf-8"), '{"seq":3}\n' * 20)
        self.assertEqual(epoch1.read_text(encoding="utf-8"), '{"seq":1}\n' * 20)
        self.assertEqual(epoch2.read_text(encoding="utf-8"), '{"seq":2}\n' * 20)

        # Even if passed as keep_file, protected epoch files must not be truncated
        removed_keep = enforce_out_cap(
            self.out_dir, max_bytes=1, keep_file=epoch1.name
        )
        self.assertEqual(removed_keep, [])
        self.assertEqual(epoch1.read_text(encoding="utf-8"), '{"seq":1}\n' * 20)

        # Rollover staging file must also be protected from pruning and truncation
        staging = self.out_dir / "vault_ledger.rollover.staging.jsonl"
        staging.write_text('{"row_type":"checkpoint","seq":4}\n', encoding="utf-8")
        removed_staging = enforce_out_cap(
            self.out_dir, max_bytes=1, keep_file=staging.name
        )
        self.assertEqual(removed_staging, [])
        self.assertTrue(staging.is_file())
        self.assertEqual(
            staging.read_text(encoding="utf-8"),
            '{"row_type":"checkpoint","seq":4}\n',
        )

    def test_parse_trace_event_counts_and_sysfs_snapshots(self) -> None:
        sample = (
            "# comment line\n"
            "  swapper/0-0 [000] d..1 1.001: sched_switch: prev=a next=b\n"
            "  swapper/0-0 [000] d..1 1.002: sched_switch: prev=b next=c\n"
            "  kworker-7 [001] d..1 1.003: cpu_frequency: state=1804800 cpu_id=0\n"
            "  kworker-7 [001] d..1 1.004: unrelated_event: foo=1\n"
        )
        counts = parse_trace_event_counts(
            sample, ("sched_switch", "cpu_frequency", "netif_rx")
        )
        self.assertEqual(counts, {"sched_switch": 2, "cpu_frequency": 1, "netif_rx": 0})
        self.assertTrue(collect_cpufreq_snapshot(self.sys_root)["available"])
        self.assertTrue(collect_devfreq_snapshot(self.sys_root)["available"])

    def test_trace_pipe_fifo_nonblocking_read_and_eagain_empty_handling(self) -> None:
        pipe_path = self.tracing / "trace_pipe"
        os.mkfifo(pipe_path)
        # Put stale data in trace to prove trace_pipe is preferred and empty pipe
        # does not fall back to trace.
        (self.tracing / "trace").write_text(
            "  stale-1 [000] d..1 1.000: sched_switch: prev=x next=y\n",
            encoding="ascii",
        )

        sentinel = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
            poll_interval=0.05,
        )

        # Open FIFO with O_RDWR | O_NONBLOCK to simulate an active kernel writer
        # without blocking in a single-threaded test.
        writer_fd = os.open(str(pipe_path), os.O_RDWR | os.O_NONBLOCK)
        try:
            # Empty pipe must return "" immediately without blocking or falling back
            self.assertEqual(sentinel._read_and_clear_trace(self.tracing / "trace"), "")

            burst = (
                "\n".join(
                    f"  kworker/0:1-12 [000] d.h1 200.000{i:03d}: irq_handler_entry: irq=42 name=msm_smd"
                    for i in range(10)
                )
                + "\n"
            )
            os.write(writer_fd, burst.encode("ascii"))

            consumed = sentinel._read_and_clear_trace(self.tracing / "trace")
            counts = parse_trace_event_counts(consumed, ("irq_handler_entry", "sched_switch"))
            self.assertEqual(counts, {"irq_handler_entry": 10, "sched_switch": 0})

            # Subsequent poll sees an empty pipe (kernel-style atomic consumption)
            self.assertEqual(sentinel._read_and_clear_trace(self.tracing / "trace"), "")
        finally:
            os.close(writer_fd)

    def test_sentinel_run_consumes_trace_pipe_fifo_and_detects_anomaly(self) -> None:
        pipe_path = self.tracing / "trace_pipe"
        os.mkfifo(pipe_path)
        # Remove trace file to verify sentinel.run() works with trace_pipe alone
        (self.tracing / "trace").unlink()

        detector = RollingRateDetector(
            window_size=10,
            min_warmup=2,
            z_threshold=2.0,
            min_anomaly_rate_hz=10.0,
        )
        self.assertIsNone(detector.observe("irq_handler_entry", 2.0))
        self.assertIsNone(detector.observe("irq_handler_entry", 2.0))

        burst = (
            "\n".join(
                f"  kworker/0:1-12 [000] d.h1 300.000{i:03d}: irq_handler_entry: irq=42 name=msm_smd"
                for i in range(40)
            )
            + "\n"
        )
        writer_fd = os.open(str(pipe_path), os.O_RDWR | os.O_NONBLOCK)
        try:
            os.write(writer_fd, burst.encode("ascii"))
            sentinel = TracepointSentinel(
                out_dir=self.out_dir,
                tracing_dir=self.tracing,
                sys_root=self.sys_root,
                poll_interval=0.05,
                detector=detector,
            )
            report = sentinel.run(duration_seconds=0.12, install_signals=False)
        finally:
            os.close(writer_fd)

        self.assertEqual(report["state"], STATE_LIVE_SENTINEL)
        self.assertEqual(report["enabled_after_teardown"], 0)
        self.assertGreaterEqual(report["anomalies_detected"], 1)
        self.assertEqual(report["total_events_observed"], 40)

    def test_nonblocking_fd_handles_eagain_and_bounds_read_size(self) -> None:
        sentinel = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
            max_trace_read_bytes=1024,
        )
        r_fd, w_fd = os.pipe()
        try:
            os.set_blocking(r_fd, False)
            # Empty POSIX pipe returns b"" without blocking
            self.assertEqual(sentinel._read_nonblocking_fd(r_fd), b"")

            # Explicit EAGAIN from os.read even if select reports readable
            with mock.patch("select.select", return_value=([r_fd], [], [])), mock.patch(
                "os.read",
                side_effect=BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable"),
            ):
                self.assertEqual(sentinel._read_nonblocking_fd(r_fd), b"")

            # Bounded read respects max_trace_read_bytes
            os.write(w_fd, b"A" * 2500)
            chunk = sentinel._read_nonblocking_fd(r_fd)
            self.assertEqual(len(chunk), 1024)
            self.assertEqual(chunk, b"A" * 1024)
        finally:
            os.close(r_fd)
            os.close(w_fd)

    def test_trace_fallback_preserves_file_unless_fixture_truncate_enabled(self) -> None:
        trace_file = self.tracing / "trace"
        payload = "  kworker-1 [000] d..1 1.001: sched_switch: prev=a next=b\n"
        trace_file.write_text(payload, encoding="ascii")

        # Default fallback reads trace without truncating
        sentinel = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
        )
        self.assertEqual(sentinel._read_and_clear_trace(trace_file), payload)
        self.assertEqual(trace_file.read_text(encoding="ascii"), payload)

        # Explicit fixture mode truncates fallback trace file
        fixture_sentinel = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
            truncate_trace_fallback=True,
        )
        self.assertEqual(fixture_sentinel._read_and_clear_trace(trace_file), payload)
        self.assertEqual(trace_file.read_text(encoding="ascii"), "")

    def test_probe_debugfs_tracing_requires_trace_pipe_readable(self) -> None:
        # Only trace exists (no trace_pipe): must NOT report DEBUGFS_READY
        res_no_pipe = probe_debugfs_tracing(
            tracing_dir=self.tracing,
            proc_mounts_path=self.root / "no_mounts",
        )
        self.assertEqual(res_no_pipe["state"], STATE_STANDBY_NO_DEBUGFS)
        self.assertEqual(res_no_pipe["reason"], "trace_pipe_unreadable")
        self.assertTrue(res_no_pipe["trace_readable"])
        self.assertFalse(res_no_pipe["trace_pipe_readable"])

        # Once readable trace_pipe is present, report DEBUGFS_READY
        os.mkfifo(self.tracing / "trace_pipe")
        res_with_pipe = probe_debugfs_tracing(
            tracing_dir=self.tracing,
            proc_mounts_path=self.root / "no_mounts",
        )
        self.assertEqual(res_with_pipe["state"], "DEBUGFS_READY")
        self.assertEqual(res_with_pipe["reason"], "debugfs_tracing_ready")
        self.assertTrue(res_with_pipe["trace_pipe_readable"])

    def test_trace_pipe_oserror_does_not_fallback_to_trace(self) -> None:
        pipe_path = self.tracing / "trace_pipe"
        os.mkfifo(pipe_path)
        stale_trace = (
            "\n".join(
                f"  kworker/0:1-12 [000] d..1 1.00{i}: sched_switch: prev=a next=b"
                for i in range(5)
            )
            + "\n"
        )
        (self.tracing / "trace").write_text(stale_trace, encoding="ascii")

        sentinel = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
        )
        with mock.patch("os.open", side_effect=PermissionError(errno.EACCES, "denied")):
            for _ in range(3):
                self.assertEqual(
                    sentinel._read_and_clear_trace(self.tracing / "trace"), ""
                )
        self.assertEqual(sentinel._trace_pipe_errors, 3)

    def test_fixture_trace_fallback_tracks_byte_offset_and_resets_on_shrink(
        self,
    ) -> None:
        trace_file = self.tracing / "trace"
        line1 = "  kworker-1 [000] d..1 1.001: sched_switch: prev=a next=b\n"
        line2 = "  kworker-1 [000] d..1 1.002: sched_switch: prev=b next=c\n"
        trace_file.write_text(line1, encoding="ascii")

        sentinel = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
        )
        # First poll reads line1; second poll does NOT double-count it
        self.assertEqual(sentinel._read_and_clear_trace(trace_file), line1)
        self.assertEqual(sentinel._read_and_clear_trace(trace_file), "")

        # Appending line2 reads only line2
        with open(trace_file, "a", encoding="ascii") as fh:
            fh.write(line2)
        self.assertEqual(sentinel._read_and_clear_trace(trace_file), line2)
        self.assertEqual(sentinel._read_and_clear_trace(trace_file), "")

        # Shrinking/truncating the file resets offset to 0
        trace_file.write_text(line1, encoding="ascii")
        self.assertEqual(sentinel._read_and_clear_trace(trace_file), line1)

    def test_split_ftrace_lines_across_max_trace_read_bytes_preserved_and_bounded(
        self,
    ) -> None:
        pipe_path = self.tracing / "trace_pipe"
        os.mkfifo(pipe_path)
        lines = [
            f"  kworker/0:1-12 [000] d..1 100.000{i:03d}: sched_switch: "
            f"prev_comm=worker_{i:02d} prev_pid={100 + i} next_comm=swapper/0"
            for i in range(20)
        ]
        payload = ("\n".join(lines) + "\n").encode("ascii")
        # Ensure payload exceeds max_trace_read_bytes=1024 so a line splits mid-chunk
        self.assertGreater(len(payload), 1024)

        sentinel = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
            max_trace_read_bytes=1024,
        )
        writer_fd = os.open(str(pipe_path), os.O_RDWR | os.O_NONBLOCK)
        try:
            os.write(writer_fd, payload)
            total_sched = 0
            for _ in range(5):
                chunk = sentinel._read_and_clear_trace(pipe_path)
                total_sched += parse_trace_event_counts(chunk, ("sched_switch",))[
                    "sched_switch"
                ]
            self.assertEqual(total_sched, 20)
            self.assertEqual(sentinel._trace_partial_line, b"")

            # A stream with no newlines must clamp carry-over buffer to MAX_PARTIAL_LINE_BYTES
            no_newline = b"X" * (MAX_PARTIAL_LINE_BYTES + 2048)
            out = sentinel._extract_complete_trace_lines(no_newline)
            self.assertEqual(out, "")
            self.assertEqual(len(sentinel._trace_partial_line), MAX_PARTIAL_LINE_BYTES)
        finally:
            os.close(writer_fd)

    def test_run_keeps_trace_pipe_fd_open_across_polls_and_closes_in_finally(
        self,
    ) -> None:
        pipe_path = self.tracing / "trace_pipe"
        os.mkfifo(pipe_path)
        (self.tracing / "trace").unlink()

        real_open = os.open
        pipe_open_count = 0

        def _counting_open(path: str, flags: int, *args: object, **kwargs: object) -> int:
            nonlocal pipe_open_count
            if Path(path) == pipe_path:
                pipe_open_count += 1
            return real_open(path, flags, *args, **kwargs)  # type: ignore[arg-type]

        writer_fd = os.open(str(pipe_path), os.O_RDWR | os.O_NONBLOCK)
        try:
            sentinel = TracepointSentinel(
                out_dir=self.out_dir,
                tracing_dir=self.tracing,
                sys_root=self.sys_root,
                poll_interval=0.05,
                oom_fn=lambda: {"accessible": True, "oom_events": []},
            )
            with mock.patch("os.open", side_effect=_counting_open):
                report = sentinel.run(duration_seconds=0.18, install_signals=False)
        finally:
            os.close(writer_fd)

        self.assertGreaterEqual(report["polls"], 2)
        self.assertEqual(pipe_open_count, 1)
        self.assertIsNone(sentinel._trace_pipe_fd)
        self.assertEqual(sentinel._trace_partial_line, b"")

    def test_dmesg_oom_delta_fails_soak_and_gate_2(self) -> None:
        pipe_path = self.tracing / "trace_pipe"
        os.mkfifo(pipe_path)
        oom_snapshots = iter(
            [
                {
                    "accessible": True,
                    "oom_events": ["[10.0] Out of memory: Killed process 100 (old)"],
                },
                {
                    "accessible": True,
                    "oom_events": [
                        "[10.0] Out of memory: Killed process 100 (old)",
                        "[99.5] Out of memory: Killed process 4242 (qcsuper)",
                    ],
                },
            ]
        )
        writer_fd = os.open(str(pipe_path), os.O_RDWR | os.O_NONBLOCK)
        try:
            sentinel = TracepointSentinel(
                out_dir=self.out_dir,
                tracing_dir=self.tracing,
                sys_root=self.sys_root,
                poll_interval=0.05,
                oom_fn=lambda: next(oom_snapshots),
            )
            report = sentinel.run(duration_seconds=0.06, install_signals=False)
        finally:
            os.close(writer_fd)

        self.assertTrue(report["dmesg_accessible"])
        self.assertEqual(
            report["new_oom_events"],
            ["[99.5] Out of memory: Killed process 4242 (qcsuper)"],
        )
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], "sentinel_oom_detected")

        # Verify Gate 2 fails when latest_soak.json records new_oom_events
        soak_path = self.out_dir / "latest_soak.json"
        saved = json.loads(soak_path.read_text(encoding="utf-8"))
        saved["elapsed_sec"] = 1205.0
        saved["lab_cpu_pct"] = 0.2
        saved["peak_total_rss_mb"] = 120.0
        write_json_atomic(soak_path, saved)
        gates = evaluate_all_gates(out_dir=self.out_dir, ring_dirs=())
        self.assertEqual(gates["gates"][1]["status"], "FAIL")
        self.assertIn("OOM event(s) detected", gates["gates"][1]["reason"])

    def test_vmstat_oom_fallback_when_dmesg_inaccessible_fails_soak_and_gate_2(
        self,
    ) -> None:
        pipe_path = self.tracing / "trace_pipe"
        os.mkfifo(pipe_path)
        fake_proc = self.root / "proc"
        fake_proc.mkdir(parents=True, exist_ok=True)
        vmstat_path = fake_proc / "vmstat"
        vmstat_path.write_text("nr_free_pages 1000\noom_kill 3\n", encoding="ascii")

        call_count = 0

        def _inaccessible_dmesg() -> dict[str, object]:
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                # Simulate an OOM kill occurring during the soak window
                vmstat_path.write_text(
                    "nr_free_pages 900\noom_kill 5\n", encoding="ascii"
                )
            return {"accessible": False, "oom_events": []}

        writer_fd = os.open(str(pipe_path), os.O_RDWR | os.O_NONBLOCK)
        try:
            sentinel = TracepointSentinel(
                out_dir=self.out_dir,
                tracing_dir=self.tracing,
                sys_root=self.sys_root,
                proc_root=fake_proc,
                poll_interval=0.05,
                oom_fn=_inaccessible_dmesg,
            )
            report = sentinel.run(duration_seconds=0.06, install_signals=False)
        finally:
            os.close(writer_fd)

        self.assertFalse(report["dmesg_accessible"])
        self.assertEqual(len(report["new_oom_events"]), 1)
        self.assertIn("oom_kill increased by 2", report["new_oom_events"][0])
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], "sentinel_oom_detected")

        # Verify Gate 2 fails on the recorded vmstat OOM delta
        soak_path = self.out_dir / "latest_soak.json"
        saved = json.loads(soak_path.read_text(encoding="utf-8"))
        saved["elapsed_sec"] = 1205.0
        saved["lab_cpu_pct"] = 0.2
        saved["peak_total_rss_mb"] = 120.0
        write_json_atomic(soak_path, saved)
        gates = evaluate_all_gates(out_dir=self.out_dir, ring_dirs=())
        self.assertEqual(gates["gates"][1]["status"], "FAIL")
        self.assertIn("OOM event(s) detected", gates["gates"][1]["reason"])

    def test_unreadable_trace_pipe_fails_soak_and_gate_2(self) -> None:
        pipe_path = self.tracing / "trace_pipe"
        os.mkfifo(pipe_path)

        sentinel = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
            poll_interval=0.05,
            oom_fn=lambda: {"accessible": True, "oom_events": []},
        )
        real_open = os.open

        def _deny_pipe_open(
            path: str, flags: int, *args: object, **kwargs: object
        ) -> int:
            if Path(path) == pipe_path:
                raise PermissionError(errno.EACCES, "denied")
            return real_open(path, flags, *args, **kwargs)  # type: ignore[arg-type]

        with mock.patch("os.open", side_effect=_deny_pipe_open):
            report = sentinel.run(duration_seconds=0.08, install_signals=False)

        self.assertGreater(report["trace_pipe_errors"], 0)
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], "sentinel_trace_pipe_errors")

        soak_path = self.out_dir / "latest_soak.json"
        saved = json.loads(soak_path.read_text(encoding="utf-8"))
        saved["status"] = "PASS"
        saved["elapsed_sec"] = 1205.0
        saved["lab_cpu_pct"] = 0.2
        saved["peak_total_rss_mb"] = 120.0
        write_json_atomic(soak_path, saved)
        g2 = evaluate_gate_2(self.out_dir)
        self.assertEqual(g2["status"], "FAIL")
        self.assertIn("trace_pipe_errors=", g2["reason"])

    def test_gate_2_distinguishes_missing_and_invalid_soak_report_files(self) -> None:
        # Missing report -> PENDING
        missing_dir = self.root / "g2_missing"
        missing_dir.mkdir()
        g2_missing = evaluate_gate_2(missing_dir)
        self.assertEqual(g2_missing["status"], "PENDING")
        self.assertIn("no soak report found", g2_missing["reason"])

        # Corrupt JSON -> FAIL with file fault only (no fallback {} field errors)
        corrupt_dir = self.root / "g2_corrupt"
        corrupt_dir.mkdir()
        (corrupt_dir / "latest_soak.json").write_text('{"status": "PASS"', encoding="utf-8")
        g2_corrupt = evaluate_gate_2(corrupt_dir)
        self.assertEqual(g2_corrupt["status"], "FAIL")
        self.assertIn("invalid JSON", g2_corrupt["reason"])
        self.assertNotIn("trace_pipe_errors", g2_corrupt["reason"])
        self.assertNotIn("oom_observable", g2_corrupt["reason"])

        # Empty JSON object {} -> FAIL with field validation errors
        empty_dir = self.root / "g2_empty"
        empty_dir.mkdir()
        (empty_dir / "latest_soak.json").write_text("{}\n", encoding="utf-8")
        g2_empty = evaluate_gate_2(empty_dir)
        self.assertEqual(g2_empty["status"], "FAIL")
        self.assertIn("soak status=None", g2_empty["reason"])
        self.assertIn("trace_pipe_errors", g2_empty["reason"])

    def test_initial_trace_pipe_open_error_fails_fast_and_reports_standby(
        self,
    ) -> None:
        pipe_path = self.tracing / "trace_pipe"
        os.mkfifo(pipe_path)
        real_open = os.open

        cases = (
            ("EBUSY", OSError(errno.EBUSY, "Device or resource busy")),
            ("EACCES", PermissionError(errno.EACCES, "Permission denied")),
        )
        for label, err in cases:
            with self.subTest(err=label):
                case_out = self.root / f"out_fail_fast_{label.lower()}"
                pipe_open_calls = 0

                def _fail_pipe_open(
                    path: str,
                    flags: int,
                    *args: object,
                    _err: OSError = err,
                    **kwargs: object,
                ) -> int:
                    nonlocal pipe_open_calls
                    if Path(path) == pipe_path:
                        pipe_open_calls += 1
                        raise _err
                    return real_open(path, flags, *args, **kwargs)  # type: ignore[arg-type]

                sentinel = TracepointSentinel(
                    out_dir=case_out,
                    tracing_dir=self.tracing,
                    sys_root=self.sys_root,
                    poll_interval=0.1,
                    oom_fn=lambda: {"accessible": True, "oom_events": []},
                )
                t0 = time.monotonic()
                with mock.patch("os.open", side_effect=_fail_pipe_open):
                    report = sentinel.run(duration_seconds=5.0, install_signals=False)
                wall_elapsed = time.monotonic() - t0

                self.assertLess(wall_elapsed, 1.0)
                self.assertEqual(pipe_open_calls, 1)
                self.assertEqual(report["polls"], 0)
                self.assertEqual(report["trace_pipe_errors"], 1)
                self.assertEqual(report["enabled_after_teardown"], 0)
                self.assertEqual(report["status"], "FAIL")
                self.assertEqual(report["reason"], "sentinel_trace_pipe_errors")
                self.assertEqual(report["state"], STATE_STANDBY_NO_DEBUGFS)
                self.assertIsNone(sentinel._trace_pipe_fd)

                # Verify all curated tracepoints were disarmed on disk
                for subsys, ev_names in CURATED_TRACEPOINTS.items():
                    for ev in ev_names:
                        val = (
                            self.tracing / "events" / subsys / ev / "enable"
                        ).read_text(encoding="ascii").strip()
                        self.assertEqual(val, "0")

                # Verify latest_soak.json persisted atomically with standby state
                saved = json.loads(
                    (case_out / "latest_soak.json").read_text(encoding="utf-8")
                )
                self.assertEqual(saved["state"], STATE_STANDBY_NO_DEBUGFS)
                self.assertEqual(saved["status"], "FAIL")
                self.assertEqual(saved["reason"], "sentinel_trace_pipe_errors")
                self.assertEqual(saved["enabled_after_teardown"], 0)
                self.assertEqual(saved["trace_pipe_errors"], 1)
                self.assertEqual(saved["polls"], 0)

                # Verify sentinel_teardown was logged
                events_lines = [
                    json.loads(line)
                    for line in (case_out / "events.jsonl")
                    .read_text(encoding="utf-8")
                    .splitlines()
                    if line.strip()
                ]
                self.assertTrue(
                    any(ev.get("event") == "sentinel_teardown" for ev in events_lines)
                )

                # Gate 2 must fail cleanly on fail-fast soak report
                g2 = evaluate_gate_2(case_out)
                self.assertEqual(g2["status"], "FAIL")
                self.assertIn("trace_pipe_errors=1", g2["reason"])
                self.assertIn("polls=0", g2["reason"])

    def test_mid_soak_fatal_trace_pipe_read_error_aborts_and_reports_standby(
        self,
    ) -> None:
        pipe_path = self.tracing / "trace_pipe"
        os.mkfifo(pipe_path)

        writer_fd = os.open(str(pipe_path), os.O_RDWR | os.O_NONBLOCK)
        try:
            for err_code in (
                errno.EBUSY,
                errno.EACCES,
                errno.EPERM,
                errno.ENODEV,
                errno.ENOENT,
            ):
                with self.subTest(errno=err_code):
                    case_out = self.root / f"out_mid_soak_{err_code}"
                    sentinel = TracepointSentinel(
                        out_dir=case_out,
                        tracing_dir=self.tracing,
                        sys_root=self.sys_root,
                        poll_interval=0.02,
                        oom_fn=lambda: {"accessible": True, "oom_events": []},
                    )
                    t0 = time.monotonic()
                    with (
                        mock.patch("select.select", return_value=([999], [], [])),
                        mock.patch(
                            "os.read",
                            side_effect=OSError(err_code, os.strerror(err_code)),
                        ),
                    ):
                        report = sentinel.run(
                            duration_seconds=5.0, install_signals=False
                        )
                    wall_elapsed = time.monotonic() - t0

                    self.assertLess(wall_elapsed, 1.0)
                    self.assertEqual(report["polls"], 1)
                    self.assertEqual(report["trace_pipe_errors"], 1)
                    self.assertEqual(report["enabled_after_teardown"], 0)
                    self.assertEqual(report["status"], "FAIL")
                    self.assertEqual(report["reason"], "sentinel_trace_pipe_errors")
                    self.assertEqual(report["state"], STATE_STANDBY_NO_DEBUGFS)
                    self.assertIsNone(sentinel._trace_pipe_fd)
        finally:
            os.close(writer_fd)

    def test_eagain_ewouldblock_benign_and_fatal_open_sets_stop_requested(
        self,
    ) -> None:
        pipe_path = self.tracing / "trace_pipe"
        os.mkfifo(pipe_path)
        sentinel = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
        )

        for benign_errno in (errno.EAGAIN, errno.EWOULDBLOCK):
            with (
                mock.patch("select.select", return_value=([999], [], [])),
                mock.patch("os.read", side_effect=OSError(benign_errno, "try again")),
            ):
                out = sentinel._read_nonblocking_fd(999)
            self.assertEqual(out, b"")
            self.assertEqual(sentinel._trace_pipe_errors, 0)
            self.assertFalse(sentinel._stop_requested)

        with mock.patch("os.open", side_effect=OSError(errno.EBUSY, "busy")):
            out_str = sentinel._read_and_clear_trace(pipe_path)
        self.assertEqual(out_str, "")
        self.assertEqual(sentinel._trace_pipe_errors, 1)
        self.assertTrue(sentinel._stop_requested)

    def test_zero_polls_fails_soak_and_gate_2(self) -> None:
        sentinel = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
            poll_interval=0.05,
            oom_fn=lambda: {"accessible": True, "oom_events": []},
        )
        report = sentinel.run(duration_seconds=0.0, install_signals=False)

        self.assertEqual(report["polls"], 0)
        self.assertEqual(report["trace_pipe_errors"], 0)
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], "sentinel_zero_polls")

        soak_path = self.out_dir / "latest_soak.json"
        saved = json.loads(soak_path.read_text(encoding="utf-8"))
        saved["status"] = "PASS"
        saved["elapsed_sec"] = 1205.0
        saved["lab_cpu_pct"] = 0.2
        saved["peak_total_rss_mb"] = 120.0
        write_json_atomic(soak_path, saved)
        g2 = evaluate_gate_2(self.out_dir)
        self.assertEqual(g2["status"], "FAIL")
        self.assertIn("polls=0", g2["reason"])

    def test_missing_dmesg_and_vmstat_oom_observability_fails_soak_and_gate_2(
        self,
    ) -> None:
        fake_proc = self.root / "proc_no_oom"
        fake_proc.mkdir(parents=True, exist_ok=True)
        (fake_proc / "vmstat").write_text("nr_free_pages 1000\n", encoding="ascii")

        sentinel = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
            proc_root=fake_proc,
            poll_interval=0.05,
            oom_fn=lambda: {"accessible": False, "oom_events": []},
        )
        report = sentinel.run(duration_seconds=0.08, install_signals=False)

        self.assertFalse(report["dmesg_accessible"])
        self.assertFalse(report["vmstat_oom_accessible"])
        self.assertFalse(report["oom_observable"])
        self.assertEqual(report["new_oom_events"], [])
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], "sentinel_oom_observability_unavailable")

        soak_path = self.out_dir / "latest_soak.json"
        saved = json.loads(soak_path.read_text(encoding="utf-8"))
        saved["status"] = "PASS"
        saved["elapsed_sec"] = 1205.0
        saved["lab_cpu_pct"] = 0.2
        saved["peak_total_rss_mb"] = 120.0
        write_json_atomic(soak_path, saved)
        g2 = evaluate_gate_2(self.out_dir)
        self.assertEqual(g2["status"], "FAIL")
        self.assertIn("oom_observable=False", g2["reason"])

    def test_tb_x704v_readable_dmesg_without_vmstat_oom_kill_passes_soak_and_gate_2(
        self,
    ) -> None:
        fake_proc = self.root / "proc_android318"
        fake_proc.mkdir(parents=True, exist_ok=True)
        (fake_proc / "vmstat").write_text("nr_free_pages 1000\n", encoding="ascii")

        sentinel = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
            proc_root=fake_proc,
            poll_interval=0.05,
            oom_fn=lambda: {"accessible": True, "oom_events": []},
        )
        with mock.patch(
            "deck.lab.vault_sentinel.sentinel.compute_cpu_overhead_pct",
            return_value=0.25,
        ):
            report = sentinel.run(duration_seconds=0.08, install_signals=False)

        self.assertTrue(report["dmesg_accessible"])
        self.assertFalse(report["vmstat_oom_accessible"])
        self.assertTrue(report["oom_observable"])
        self.assertGreater(report["polls"], 0)
        self.assertEqual(report["trace_pipe_errors"], 0)
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["reason"], "sentinel_soak_complete")

        soak_path = self.out_dir / "latest_soak.json"
        saved = json.loads(soak_path.read_text(encoding="utf-8"))
        saved["elapsed_sec"] = 1205.0
        saved["lab_cpu_pct"] = 0.25
        saved["peak_total_rss_mb"] = 120.0
        write_json_atomic(soak_path, saved)
        g2 = evaluate_gate_2(self.out_dir)
        self.assertEqual(g2["status"], "PASS", g2)

    def test_vmstat_oom_delta_with_readable_dmesg_fails_soak_and_gate_2(self) -> None:
        fake_proc = self.root / "proc_wrapped_dmesg"
        fake_proc.mkdir(parents=True, exist_ok=True)
        vmstat_path = fake_proc / "vmstat"
        vmstat_path.write_text("nr_free_pages 1000\noom_kill 2\n", encoding="ascii")

        call_count = 0

        def _readable_dmesg_no_new_lines() -> dict[str, object]:
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                vmstat_path.write_text(
                    "nr_free_pages 800\noom_kill 4\n", encoding="ascii"
                )
            return {"accessible": True, "oom_events": []}

        sentinel = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
            proc_root=fake_proc,
            poll_interval=0.05,
            oom_fn=_readable_dmesg_no_new_lines,
        )
        report = sentinel.run(duration_seconds=0.08, install_signals=False)

        self.assertTrue(report["dmesg_accessible"])
        self.assertTrue(report["vmstat_oom_accessible"])
        self.assertTrue(report["oom_observable"])
        self.assertEqual(len(report["new_oom_events"]), 1)
        self.assertIn("vmstat oom_kill increased by 2", report["new_oom_events"][0])
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], "sentinel_oom_detected")

        soak_path = self.out_dir / "latest_soak.json"
        saved = json.loads(soak_path.read_text(encoding="utf-8"))
        saved["elapsed_sec"] = 1205.0
        saved["lab_cpu_pct"] = 0.2
        saved["peak_total_rss_mb"] = 120.0
        write_json_atomic(soak_path, saved)
        g2 = evaluate_gate_2(self.out_dir)
        self.assertEqual(g2["status"], "FAIL")
        self.assertIn("OOM event(s) detected", g2["reason"])

    def test_failed_teardown_write_and_unreadable_readback_fails_soak_and_gate_2(
        self,
    ) -> None:
        sentinel = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
            poll_interval=0.05,
            oom_fn=lambda: {"accessible": True, "oom_events": []},
        )
        from deck.lab.vault_sentinel import sentinel as sentinel_mod

        real_write_ascii = sentinel_mod._write_regular_ascii
        real_read_opt = sentinel_mod._read_text_opt

        def _fail_disable_write(target_path: Path, data: str) -> None:
            if target_path.name == "enable" and data.strip() == "0":
                raise OSError(errno.EIO, "teardown write failed")
            real_write_ascii(target_path, data)

        def _fail_readback(target_path: Path) -> str | None:
            if target_path.name == "enable" and sentinel._enabled_paths:
                return None
            return real_read_opt(target_path)

        # Case 1: Both teardown write and readback fail -> enabled_after_teardown > 0 & failed_paths non-empty
        with (
            mock.patch(
                "deck.lab.vault_sentinel.sentinel._write_regular_ascii",
                side_effect=_fail_disable_write,
            ),
            mock.patch(
                "deck.lab.vault_sentinel.sentinel._read_text_opt",
                side_effect=_fail_readback,
            ),
        ):
            report = sentinel.run(duration_seconds=0.08, install_signals=False)

        self.assertGreater(report["enabled_after_teardown"], 0)
        self.assertGreater(len(report["teardown"]["failed_paths"]), 0)
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], "sentinel_budget_or_teardown_failed")

        soak_path = self.out_dir / "latest_soak.json"
        saved = json.loads(soak_path.read_text(encoding="utf-8"))
        saved["status"] = "PASS"
        saved["elapsed_sec"] = 1205.0
        saved["lab_cpu_pct"] = 0.2
        saved["peak_total_rss_mb"] = 120.0
        write_json_atomic(soak_path, saved)
        g2 = evaluate_gate_2(self.out_dir)
        self.assertEqual(g2["status"], "FAIL")
        self.assertIn("teardown failed_paths non-empty", g2["reason"])

        # Reset enable files to "0" before Case 2
        for subsys, ev_names in CURATED_TRACEPOINTS.items():
            for ev in ev_names:
                (self.tracing / "events" / subsys / ev / "enable").write_text(
                    "0\n", encoding="ascii"
                )

        # Case 2: Teardown write fails even if readback returns "0" -> failed_paths still fails soak & Gate 2
        sentinel2 = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
            poll_interval=0.05,
            oom_fn=lambda: {"accessible": True, "oom_events": []},
        )
        with (
            mock.patch(
                "deck.lab.vault_sentinel.sentinel._write_regular_ascii",
                side_effect=_fail_disable_write,
            ),
            mock.patch(
                "deck.lab.vault_sentinel.sentinel._read_text_opt",
                side_effect=lambda p: "0",
            ),
        ):
            report2 = sentinel2.run(duration_seconds=0.08, install_signals=False)

        self.assertEqual(report2["enabled_after_teardown"], 0)
        self.assertGreater(len(report2["teardown"]["failed_paths"]), 0)
        self.assertEqual(report2["status"], "FAIL")
        self.assertEqual(report2["reason"], "sentinel_budget_or_teardown_failed")

        saved2 = json.loads(soak_path.read_text(encoding="utf-8"))
        saved2["status"] = "PASS"
        saved2["elapsed_sec"] = 1205.0
        saved2["lab_cpu_pct"] = 0.2
        saved2["peak_total_rss_mb"] = 120.0
        write_json_atomic(soak_path, saved2)
        g2_failed_paths = evaluate_gate_2(self.out_dir)
        self.assertEqual(g2_failed_paths["status"], "FAIL")
        self.assertIn("teardown failed_paths non-empty", g2_failed_paths["reason"])

    def test_truncated_final_poll_skips_scoring_for_steady_traffic(self) -> None:
        trace_file = self.tracing / "trace"

        class FakeClock:
            def __init__(self, start: float = 100.0) -> None:
                self.now = start
                self.sleeps: list[float] = []

            def monotonic(self) -> float:
                return self.now

            def sleep(self, seconds: float) -> None:
                self.sleeps.append(seconds)
                self.now += seconds
                idx = len(self.sleeps)
                with trace_file.open("a", encoding="ascii") as fh:
                    fh.write(
                        f"  sh-123 [000] .... {self.now:.6f}: sched_switch: prev_comm=sh seq={idx}\n"
                    )

        clock = FakeClock()
        detector = RollingRateDetector(
            window_size=30,
            min_warmup=3,
            z_threshold=3.0,
            min_anomaly_rate_hz=5.0,
        )
        sentinel = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
            poll_interval=1.0,
            detector=detector,
            oom_fn=lambda: {"accessible": True, "oom_events": []},
        )

        with (
            mock.patch(
                "deck.lab.vault_sentinel.sentinel.time.monotonic",
                side_effect=clock.monotonic,
            ),
            mock.patch(
                "deck.lab.vault_sentinel.sentinel.time.sleep",
                side_effect=clock.sleep,
            ),
        ):
            report = sentinel.run(duration_seconds=5.01, install_signals=False)

        self.assertEqual(report["state"], STATE_LIVE_SENTINEL)
        self.assertEqual(report["polls"], 6)
        self.assertEqual(report["total_events_observed"], 6)
        self.assertEqual(report["anomalies_detected"], 0)
        self.assertEqual(report["elapsed_sec"], 5.01)
        self.assertEqual(report["enabled_after_teardown"], 0)
        self.assertEqual(len(clock.sleeps), 6)
        self.assertAlmostEqual(clock.sleeps[-1], 0.01, places=6)
        self.assertEqual(list(detector._history["sched_switch"]), [1.0] * 5)
        anomalies_path = self.out_dir / "anomalies.jsonl"
        if anomalies_path.exists():
            self.assertEqual(anomalies_path.read_text(encoding="utf-8").strip(), "")

    def test_zero_event_truncated_tail_preserves_rolling_baseline(self) -> None:
        trace_file = self.tracing / "trace"

        class FakeClock:
            def __init__(self, start: float = 100.0) -> None:
                self.now = start
                self.sleeps: list[float] = []

            def monotonic(self) -> float:
                return self.now

            def sleep(self, seconds: float) -> None:
                self.sleeps.append(seconds)
                self.now += seconds
                idx = len(self.sleeps)
                # Emit 1 event on each of the 5 full polls; emit 0 events on the 0.01s tail.
                if idx <= 5:
                    with trace_file.open("a", encoding="ascii") as fh:
                        fh.write(
                            f"  sh-123 [000] .... {self.now:.6f}: sched_switch: prev_comm=sh seq={idx}\n"
                        )

        clock = FakeClock()
        detector = RollingRateDetector(
            window_size=30,
            min_warmup=3,
            z_threshold=3.0,
            min_anomaly_rate_hz=5.0,
        )
        sentinel = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
            poll_interval=1.0,
            detector=detector,
            oom_fn=lambda: {"accessible": True, "oom_events": []},
        )

        with (
            mock.patch(
                "deck.lab.vault_sentinel.sentinel.time.monotonic",
                side_effect=clock.monotonic,
            ),
            mock.patch(
                "deck.lab.vault_sentinel.sentinel.time.sleep",
                side_effect=clock.sleep,
            ),
        ):
            report = sentinel.run(duration_seconds=5.01, install_signals=False)

        self.assertEqual(report["polls"], 6)
        self.assertEqual(report["total_events_observed"], 5)
        self.assertEqual(report["anomalies_detected"], 0)
        # Truncated tail must not append a 0.0 Hz sample to rolling history.
        self.assertEqual(list(detector._history["sched_switch"]), [1.0] * 5)

    def test_full_window_burst_still_triggers_anomaly_with_truncated_window_guard(
        self,
    ) -> None:
        trace_file = self.tracing / "trace"

        class FakeClock:
            def __init__(self, start: float = 100.0) -> None:
                self.now = start
                self.sleeps: list[float] = []

            def monotonic(self) -> float:
                return self.now

            def sleep(self, seconds: float) -> None:
                self.sleeps.append(seconds)
                self.now += seconds
                idx = len(self.sleeps)
                count = 20 if idx == 4 else 1
                with trace_file.open("a", encoding="ascii") as fh:
                    for n in range(count):
                        fh.write(
                            f"  sh-123 [000] .... {self.now:.6f}: sched_switch: prev_comm=sh seq={idx}_{n}\n"
                        )

        clock = FakeClock()
        detector = RollingRateDetector(
            window_size=30,
            min_warmup=3,
            z_threshold=3.0,
            min_anomaly_rate_hz=5.0,
        )
        sentinel = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
            poll_interval=1.0,
            detector=detector,
            oom_fn=lambda: {"accessible": True, "oom_events": []},
        )

        with (
            mock.patch(
                "deck.lab.vault_sentinel.sentinel.time.monotonic",
                side_effect=clock.monotonic,
            ),
            mock.patch(
                "deck.lab.vault_sentinel.sentinel.time.sleep",
                side_effect=clock.sleep,
            ),
        ):
            report = sentinel.run(duration_seconds=4.01, install_signals=False)

        self.assertEqual(report["polls"], 5)
        self.assertEqual(report["total_events_observed"], 24)
        self.assertEqual(report["anomalies_detected"], 1)
        anomalies = [
            json.loads(line)
            for line in (self.out_dir / "anomalies.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
            if line.strip()
        ]
        self.assertEqual(len(anomalies), 1)
        self.assertEqual(anomalies[0]["anomaly"]["event"], "sched_switch")
        self.assertEqual(anomalies[0]["anomaly"]["count"], 20)
        self.assertEqual(anomalies[0]["anomaly"]["window_sec"], 1.0)
        self.assertEqual(anomalies[0]["anomaly"]["rate_hz"], 20.0)

    def test_sub_threshold_duration_runs_one_poll_without_scoring(self) -> None:
        trace_file = self.tracing / "trace"
        short_duration = 0.25 * MIN_SCORE_WINDOW_RATIO

        class FakeClock:
            def __init__(self, start: float = 100.0) -> None:
                self.now = start
                self.sleeps: list[float] = []

            def monotonic(self) -> float:
                return self.now

            def sleep(self, seconds: float) -> None:
                self.sleeps.append(seconds)
                self.now += seconds
                with trace_file.open("a", encoding="ascii") as fh:
                    fh.write(
                        f"  sh-123 [000] .... {self.now:.6f}: sched_switch: prev_comm=sh\n"
                    )

        clock = FakeClock()
        detector = RollingRateDetector(
            window_size=30,
            min_warmup=2,
            z_threshold=2.0,
            min_anomaly_rate_hz=5.0,
        )
        detector.observe("sched_switch", 1.0)
        detector.observe("sched_switch", 1.0)

        sentinel = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
            poll_interval=1.0,
            detector=detector,
            oom_fn=lambda: {"accessible": True, "oom_events": []},
        )

        with (
            mock.patch(
                "deck.lab.vault_sentinel.sentinel.time.monotonic",
                side_effect=clock.monotonic,
            ),
            mock.patch(
                "deck.lab.vault_sentinel.sentinel.time.sleep",
                side_effect=clock.sleep,
            ),
        ):
            report = sentinel.run(
                duration_seconds=short_duration, install_signals=False
            )

        self.assertEqual(report["state"], STATE_LIVE_SENTINEL)
        self.assertEqual(report["polls"], 1)
        self.assertEqual(report["total_events_observed"], 1)
        self.assertEqual(report["anomalies_detected"], 0)
        self.assertEqual(report["enabled_after_teardown"], 0)
        self.assertEqual(list(detector._history["sched_switch"]), [1.0, 1.0])

    def test_fifo_at_trace_does_not_hang_and_probe_rejects(self) -> None:
        trace_path = self.tracing / "trace"
        trace_path.unlink()
        os.mkfifo(trace_path)

        probe = probe_debugfs_tracing(
            tracing_dir=self.tracing,
            proc_mounts_path=self.root / "no_mounts",
        )
        self.assertFalse(probe["trace_readable"])
        self.assertEqual(probe["state"], STATE_STANDBY_NO_DEBUGFS)

        sentinel = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
            poll_interval=0.05,
            truncate_trace_fallback=True,
        )
        t0 = time.monotonic()
        self.assertEqual(sentinel._read_and_clear_trace(trace_path), "")
        report = sentinel.run(duration_seconds=0.1, install_signals=False)
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertEqual(report["state"], STATE_STANDBY_NO_DEBUGFS)
        self.assertEqual(report["reason"], "debugfs_tracing_unavailable")
        self.assertEqual(report["polls"], 0)

    def test_symlink_at_trace_with_truncate_fallback_no_leak_or_truncation(
        self,
    ) -> None:
        victim = self.root / "victim_trace.txt"
        victim_payload = (
            "  secret-1 [000] d..1 1.001: sched_switch: prev=secret next=canary\n"
        )
        victim.write_text(victim_payload, encoding="ascii")

        trace_path = self.tracing / "trace"
        trace_path.unlink()
        os.symlink(victim, trace_path)

        probe = probe_debugfs_tracing(
            tracing_dir=self.tracing,
            proc_mounts_path=self.root / "no_mounts",
        )
        self.assertFalse(probe["trace_readable"])

        sentinel = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
            poll_interval=0.05,
            truncate_trace_fallback=True,
        )
        self.assertEqual(sentinel._read_and_clear_trace(trace_path), "")
        self.assertEqual(victim.read_text(encoding="ascii"), victim_payload)

        report = sentinel.run(duration_seconds=0.1, install_signals=False)
        self.assertEqual(report["state"], STATE_STANDBY_NO_DEBUGFS)
        self.assertEqual(report["reason"], "debugfs_tracing_unavailable")
        self.assertEqual(victim.read_text(encoding="ascii"), victim_payload)

    def test_symlink_at_enable_no_external_overwrite_and_clean_teardown(
        self,
    ) -> None:
        victim = self.root / "victim_enable.txt"
        victim.write_text("0\n", encoding="ascii")

        first_subsys = next(iter(CURATED_TRACEPOINTS))
        first_ev = CURATED_TRACEPOINTS[first_subsys][0]
        symlink_enable = self.tracing / "events" / first_subsys / first_ev / "enable"
        symlink_enable.unlink()
        os.symlink(victim, symlink_enable)

        # Also place a FIFO at a second enable path to verify non-blocking rejection
        second_ev = CURATED_TRACEPOINTS[first_subsys][1]
        fifo_enable = self.tracing / "events" / first_subsys / second_ev / "enable"
        fifo_enable.unlink()
        os.mkfifo(fifo_enable)

        total_curated = sum(len(evs) for evs in CURATED_TRACEPOINTS.values())
        probe = probe_debugfs_tracing(
            tracing_dir=self.tracing,
            proc_mounts_path=self.root / "no_mounts",
        )
        self.assertEqual(probe["curated_controllable_count"], total_curated - 2)
        subsys_entries = {e["event"]: e for e in probe["curated_available"][first_subsys]}
        self.assertFalse(subsys_entries[first_ev]["exists"])
        self.assertFalse(subsys_entries[first_ev]["writable"])
        self.assertFalse(subsys_entries[second_ev]["exists"])
        self.assertFalse(subsys_entries[second_ev]["writable"])

        sentinel = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
            poll_interval=0.05,
            oom_fn=lambda: {"accessible": True, "oom_events": []},
        )
        t0 = time.monotonic()
        report = sentinel.run(duration_seconds=0.08, install_signals=False)
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertEqual(report["state"], STATE_LIVE_SENTINEL)
        self.assertEqual(victim.read_text(encoding="ascii"), "0\n")
        self.assertNotIn(first_ev, report["monitored_events"])
        self.assertNotIn(second_ev, report["monitored_events"])
        self.assertEqual(report["teardown"]["disabled_count"], total_curated - 2)
        self.assertEqual(report["teardown"]["failed_paths"], [])
        self.assertEqual(report["enabled_after_teardown"], 0)

        # Mid-run swap of an already-enabled tracepoint to a symlink must not
        # overwrite the victim during disable_all_enabled() and must report failure.
        victim_teardown = self.root / "victim_teardown.txt"
        victim_teardown.write_text("KEEP-ME\n", encoding="ascii")
        sentinel2 = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
        )
        enabled = sentinel2._enable_curated(self.tracing)
        self.assertEqual(len(enabled), total_curated - 2)
        swapped_enable = sentinel2._enabled_paths[0]
        swapped_enable.unlink()
        os.symlink(victim_teardown, swapped_enable)
        teardown = sentinel2.disable_all_enabled()
        self.assertEqual(victim_teardown.read_text(encoding="ascii"), "KEEP-ME\n")
        self.assertIn(str(swapped_enable), teardown["failed_paths"])
        self.assertIn(str(swapped_enable), teardown["remaining_enabled"])
        self.assertEqual(teardown["enabled_after_teardown"], 1)

    def test_symlink_at_trace_pipe_triggers_fatal_error_without_leak_or_fallback(
        self,
    ) -> None:
        victim = self.root / "victim_pipe.txt"
        victim_payload = (
            "  secret-9 [000] d..1 9.001: sched_switch: prev=secret next=leak\n"
        )
        victim.write_text(victim_payload, encoding="ascii")

        # Populate regular trace file to prove symlinked trace_pipe never falls back to trace
        (self.tracing / "trace").write_text(
            "  fallback-1 [000] d..1 1.001: sched_switch: prev=a next=b\n",
            encoding="ascii",
        )
        pipe_path = self.tracing / "trace_pipe"
        os.symlink(victim, pipe_path)

        probe = probe_debugfs_tracing(
            tracing_dir=self.tracing,
            proc_mounts_path=self.root / "no_mounts",
        )
        self.assertFalse(probe["trace_pipe_readable"])
        self.assertEqual(probe["state"], STATE_STANDBY_NO_DEBUGFS)
        self.assertEqual(probe["reason"], "trace_pipe_unreadable")

        # Direct _read_and_clear_trace must reject symlink with fatal ELOOP without fallback
        sentinel = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
        )
        self.assertEqual(sentinel._read_and_clear_trace(self.tracing / "trace"), "")
        self.assertEqual(sentinel._trace_pipe_errors, 1)
        self.assertTrue(sentinel._stop_requested)

        # Full run() with symlinked trace_pipe must fail fast with trace_pipe_errors,
        # without reading victim or falling back to trace, and tear down cleanly.
        sentinel_run = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
            poll_interval=0.1,
            oom_fn=lambda: {"accessible": True, "oom_events": []},
        )
        t0 = time.monotonic()
        report = sentinel_run.run(duration_seconds=5.0, install_signals=False)
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertEqual(report["state"], STATE_STANDBY_NO_DEBUGFS)
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["reason"], "sentinel_trace_pipe_errors")
        self.assertEqual(report["trace_pipe_errors"], 1)
        self.assertEqual(report["polls"], 0)
        self.assertEqual(report["total_events_observed"], 0)
        self.assertEqual(report["enabled_after_teardown"], 0)

        # Dangling symlink at trace_pipe must also fail closed without falling back to trace
        pipe_path.unlink()
        os.symlink(self.root / "nonexistent_victim.txt", pipe_path)
        sentinel_dangling = TracepointSentinel(
            out_dir=self.out_dir,
            tracing_dir=self.tracing,
            sys_root=self.sys_root,
        )
        self.assertEqual(
            sentinel_dangling._read_and_clear_trace(self.tracing / "trace"), ""
        )
        self.assertEqual(sentinel_dangling._trace_pipe_errors, 1)
        self.assertTrue(sentinel_dangling._stop_requested)

    def test_check_debugfs_mounts_still_follows_proc_mounts_symlink(self) -> None:
        from deck.lab.vault_sentinel.sentinel import check_debugfs_mounts

        real_mounts = self.root / "self_mounts"
        real_mounts.write_text(
            "tracefs /sys/kernel/tracing tracefs rw,relatime 0 0\n",
            encoding="ascii",
        )
        mounts_link = self.root / "proc_mounts_symlink"
        os.symlink(real_mounts, mounts_link)

        info = check_debugfs_mounts(proc_mounts_path=mounts_link)
        self.assertTrue(info["proc_mounts_readable"])
        self.assertTrue(info["tracefs_mounted"])
        self.assertEqual(info["tracefs_mounts"], ["/sys/kernel/tracing"])


class TestGraduationGates(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="vault_gates_test_")
        self.root = Path(self.tmp.name)
        self.out_dir = self.root / "out"
        self.ring_dir = self.root / "ring"
        self.rfdb = self.root / "rf.db"
        self.hwrng = _create_fake_hwrng(self.root / "hwrng")
        _create_rfdb_with_segments(self.rfdb, self.ring_dir, count=5)
        self.usb_eviction_key_path = self.root / "usb_pull_token"
        self.usb_eviction_key_path.write_text(
            "test-graduation-gates-eviction-secret-0123456789abcdef\n",
            encoding="utf-8",
        )
        os.chmod(self.usb_eviction_key_path, 0o600)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_gates_pending_when_empty(self) -> None:
        res = evaluate_all_gates(out_dir=self.out_dir, ring_dirs=(self.ring_dir,))
        self.assertFalse(res["graduation_ready"])
        self.assertEqual(res["gates"][0]["status"], "PENDING")
        self.assertEqual(res["gates"][1]["status"], "PENDING")
        self.assertEqual(res["gates"][2]["status"], "PENDING")
        self.assertEqual(res["gates"][3]["status"], "BLOCKED")

    def test_gates_pass_when_all_criteria_met_and_fail_on_budget_violation(
        self,
    ) -> None:
        seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        run_tamper_detection_check(
            ledger_path=self.out_dir / "vault_ledger.db",
            key_path=self.out_dir / "vault_key.json",
            ring_dirs=(self.ring_dir,),
            out_dir=self.out_dir,
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        write_json_atomic(
            self.out_dir / "latest_probe.json",
            {
                "preflight": {
                    "hwrng": {"live_read_ok": True},
                    "debugfs": {"state": "DEBUGFS_READY"},
                    "ring_manifest": {"accessible": True},
                }
            },
        )
        write_json_atomic(
            self.out_dir / "latest_soak.json",
            {
                "status": "PASS",
                "elapsed_sec": 1205.0,
                "lab_cpu_pct": 0.45,
                "peak_total_rss_mb": 198.2,
                "polls": 1200,
                "trace_pipe_errors": 0,
                "oom_observable": True,
                "teardown": {"failed_paths": []},
                "enabled_after_teardown": 0,
                "new_oom_events": [],
            },
        )

        res = evaluate_all_gates(
            out_dir=self.out_dir,
            ring_dirs=(self.ring_dir,),
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertTrue(res["graduation_ready"], res)
        self.assertEqual(res["gates"][3]["status"], "READY")

        # Violating CPU budget (>= 2%) or leaving tracepoint enabled must FAIL Gate 2
        write_json_atomic(
            self.out_dir / "latest_soak.json",
            {
                "status": "PASS",
                "elapsed_sec": 1205.0,
                "lab_cpu_pct": 2.4,
                "peak_total_rss_mb": 198.2,
                "polls": 1200,
                "trace_pipe_errors": 0,
                "oom_observable": True,
                "teardown": {"failed_paths": []},
                "enabled_after_teardown": 1,
                "new_oom_events": [],
            },
        )
        res_fail = evaluate_all_gates(
            out_dir=self.out_dir,
            ring_dirs=(self.ring_dir,),
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertFalse(res_fail["graduation_ready"])
        self.assertEqual(res_fail["gates"][1]["status"], "FAIL")
        self.assertEqual(res_fail["gates"][3]["status"], "BLOCKED")

    def test_gate_2_rejects_missing_or_invalid_sentinel_invariants(self) -> None:
        base_soak = {
            "status": "PASS",
            "elapsed_sec": 1205.0,
            "lab_cpu_pct": 0.45,
            "peak_total_rss_mb": 198.2,
            "polls": 1200,
            "trace_pipe_errors": 0,
            "oom_observable": True,
            "teardown": {"failed_paths": []},
            "enabled_after_teardown": 0,
            "new_oom_events": [],
        }
        write_json_atomic(self.out_dir / "latest_soak.json", base_soak)
        self.assertEqual(evaluate_gate_2(self.out_dir)["status"], "PASS")

        cases = [
            ("missing_trace_pipe_errors", {k: v for k, v in base_soak.items() if k != "trace_pipe_errors"}, "trace_pipe_errors missing"),
            ("nonzero_trace_pipe_errors", {**base_soak, "trace_pipe_errors": 2}, "trace_pipe_errors=2"),
            ("bool_trace_pipe_errors", {**base_soak, "trace_pipe_errors": False}, "trace_pipe_errors missing or invalid"),
            ("missing_polls", {k: v for k, v in base_soak.items() if k != "polls"}, "polls missing"),
            ("zero_polls", {**base_soak, "polls": 0}, "polls=0"),
            ("bool_polls", {**base_soak, "polls": True}, "polls missing or invalid"),
            ("missing_teardown", {k: v for k, v in base_soak.items() if k != "teardown"}, "teardown.failed_paths missing"),
            ("missing_failed_paths", {**base_soak, "teardown": {}}, "teardown.failed_paths missing"),
            ("nonempty_failed_paths", {**base_soak, "teardown": {"failed_paths": ["/sys/kernel/debug/tracing/events/irq/irq_handler_entry/enable"]}}, "teardown failed_paths non-empty"),
            ("missing_oom_observable", {k: v for k, v in base_soak.items() if k != "oom_observable"}, "oom_observable=None"),
            ("false_oom_observable", {**base_soak, "oom_observable": False}, "oom_observable=False"),
            ("nonbool_oom_observable", {**base_soak, "oom_observable": 1}, "oom_observable=1"),
        ]
        for label, payload, expected_substr in cases:
            with self.subTest(case=label):
                write_json_atomic(self.out_dir / "latest_soak.json", payload)
                g2 = evaluate_gate_2(self.out_dir)
                self.assertEqual(g2["status"], "FAIL", g2)
                self.assertIn(expected_substr, g2["reason"], g2)

    def test_gate_3_fails_closed_on_non_ascii_digests_and_malformed_size(self) -> None:
        seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        g3_ok = evaluate_gate_3(self.out_dir, ring_dirs=(self.ring_dir,))
        self.assertEqual(g3_ok["status"], "PASS", g3_ok)

        db_path = self.out_dir / "vault_ledger.db"
        ledger_path = self.out_dir / "vault_ledger.jsonl"
        export_ledger_to_jsonl(db_path, ledger_path)
        for p in (db_path, *sqlite_sidecar_paths(db_path)):
            if p.exists() or p.is_symlink():
                p.unlink()
        original_lines = ledger_path.read_text(encoding="utf-8").splitlines()

        cases = [
            ("non_ascii_chain_hash", "chain_hash", "caf\u00e9" + "0" * 60, "chain_hash_mismatch"),
            ("non_ascii_signature", "signature", "caf\u00e9" + "0" * 60, "signature_mismatch"),
            ("non_ascii_sha256", "sha256", "caf\u00e9" + "0" * 60, "file_sha_mismatch"),
            ("string_size", "size", "not-an-int", "file_size_mismatch"),
            ("none_size", "size", None, "file_size_mismatch"),
            ("true_size", "size", True, "file_size_mismatch"),
            ("false_size", "size", False, "file_size_mismatch"),
        ]
        for label, field, bad_val, expected_err in cases:
            with self.subTest(case=label):
                mutated = list(original_lines)
                row0 = json.loads(mutated[0])
                row0[field] = bad_val
                mutated[0] = json.dumps(row0, sort_keys=True, separators=(",", ":"))
                ledger_path.write_text("\n".join(mutated) + "\n", encoding="utf-8")

                g3 = evaluate_gate_3(self.out_dir, ring_dirs=(self.ring_dir,))
                self.assertEqual(g3["status"], "FAIL", g3)
                errs = [e["err"] for e in g3["errors"]]
                self.assertIn(expected_err, errs, g3)

    def test_gate_1_fails_closed_on_malformed_preflight_and_tamper_fields(self) -> None:
        base_probe = {
            "preflight": {
                "hwrng": {"live_read_ok": True},
                "debugfs": {"state": "DEBUGFS_READY"},
                "ring_manifest": {"accessible": True},
            }
        }
        base_tamper = {
            "passed": True,
            "reason": "1-byte file, ledger, and forged-eviction tamper all detected",
            "verified_segments": 5,
            "live_verified_segments": 5,
            "file_tamper_detected": True,
            "ledger_tamper_detected": True,
            "eviction_tamper_detected": True,
            "eviction_key_trusted": True,
            "eviction_key_error": None,
            "eviction_tamper_errors": [{"err": "eviction_sig_invalid"}],
        }

        write_json_atomic(self.out_dir / "latest_probe.json", base_probe)
        write_json_atomic(self.out_dir / "latest_tamper_check.json", base_tamper)
        g1_ok = evaluate_gate_1(
            self.out_dir, usb_eviction_key_path=self.usb_eviction_key_path
        )
        self.assertEqual(g1_ok["status"], "PASS", g1_ok)

        # Opt-in disabled (preflight is None) must preserve PENDING
        write_json_atomic(self.out_dir / "latest_probe.json", {"preflight": None})
        g1_pending = evaluate_gate_1(
            self.out_dir, usb_eviction_key_path=self.usb_eviction_key_path
        )
        self.assertEqual(g1_pending["status"], "PENDING", g1_pending)

        preflight_cases = [
            ("preflight_string", {"preflight": "bad"}, "preflight section invalid"),
            ("preflight_list", {"preflight": []}, "preflight section invalid"),
            ("preflight_empty_str", {"preflight": ""}, "preflight section invalid"),
            ("preflight_false", {"preflight": False}, "preflight section invalid"),
            ("preflight_empty_dict", {"preflight": {}}, "preflight hwrng section invalid"),
            (
                "hwrng_null",
                {"preflight": {**base_probe["preflight"], "hwrng": None}},
                "preflight hwrng section invalid",
            ),
            (
                "debugfs_list",
                {"preflight": {**base_probe["preflight"], "debugfs": []}},
                "preflight debugfs section invalid",
            ),
            (
                "ring_manifest_str",
                {"preflight": {**base_probe["preflight"], "ring_manifest": "ok"}},
                "preflight ring_manifest section invalid",
            ),
            (
                "live_read_ok_str_false",
                {"preflight": {**base_probe["preflight"], "hwrng": {"live_read_ok": "false"}}},
                "live_read_ok='false'",
            ),
            (
                "accessible_str_false",
                {"preflight": {**base_probe["preflight"], "ring_manifest": {"accessible": "false"}}},
                "accessible='false'",
            ),
        ]
        for label, probe_payload, expected_substr in preflight_cases:
            with self.subTest(preflight_case=label):
                write_json_atomic(self.out_dir / "latest_probe.json", probe_payload)
                write_json_atomic(self.out_dir / "latest_tamper_check.json", base_tamper)
                g1 = evaluate_gate_1(
                    self.out_dir, usb_eviction_key_path=self.usb_eviction_key_path
                )
                self.assertEqual(g1["status"], "FAIL", g1)
                self.assertIn(expected_substr, g1["reason"], g1)

        write_json_atomic(self.out_dir / "latest_probe.json", base_probe)
        tamper_cases = [
            ("verified_segments_str", {**base_tamper, "verified_segments": "not-an-int"}, "verified_segments missing or invalid"),
            ("verified_segments_numeric_str", {**base_tamper, "verified_segments": "5"}, "verified_segments missing or invalid"),
            ("verified_segments_bool", {**base_tamper, "verified_segments": True}, "verified_segments missing or invalid"),
            ("verified_segments_float", {**base_tamper, "verified_segments": 5.5}, "verified_segments missing or invalid"),
            ("verified_segments_negative", {**base_tamper, "verified_segments": -1}, "verified_segments missing or invalid"),
            ("verified_segments_omitted", {k: v for k, v in base_tamper.items() if k != "verified_segments"}, "verified_segments missing or invalid"),
            ("live_verified_segments_omitted", {k: v for k, v in base_tamper.items() if k != "live_verified_segments"}, "live_verified_segments missing or invalid"),
            ("live_verified_segments_zero", {**base_tamper, "live_verified_segments": 0}, "live_verified_segments missing or invalid"),
            ("live_verified_segments_str", {**base_tamper, "live_verified_segments": "5"}, "live_verified_segments missing or invalid"),
            ("live_verified_segments_bool", {**base_tamper, "live_verified_segments": True}, "live_verified_segments missing or invalid"),
            ("passed_str_false", {**base_tamper, "passed": "false"}, "tamper check failed"),
            ("file_tamper_str_false", {**base_tamper, "file_tamper_detected": "false"}, "1-byte ring file tamper not detected"),
            ("ledger_tamper_str_false", {**base_tamper, "ledger_tamper_detected": "false"}, "1-byte ledger row tamper not detected"),
            ("eviction_tamper_str_false", {**base_tamper, "eviction_tamper_detected": "false"}, "forged USB eviction tamper not detected"),
            ("eviction_key_trusted_omitted", {k: v for k, v in base_tamper.items() if k != "eviction_key_trusted"}, "tamper report recorded untrusted eviction key"),
            ("eviction_key_trusted_str_false", {**base_tamper, "eviction_key_trusted": "false"}, "tamper report recorded untrusted eviction key"),
            ("eviction_key_trusted_int_one", {**base_tamper, "eviction_key_trusted": 1}, "tamper report recorded untrusted eviction key"),
        ]
        for label, tamper_payload, expected_substr in tamper_cases:
            with self.subTest(tamper_case=label):
                write_json_atomic(self.out_dir / "latest_tamper_check.json", tamper_payload)
                g1 = evaluate_gate_1(
                    self.out_dir, usb_eviction_key_path=self.usb_eviction_key_path
                )
                self.assertEqual(g1["status"], "FAIL", g1)
                self.assertIn(expected_substr, g1["reason"], g1)

    def test_gate_3_fails_closed_on_non_regular_ledger_or_key_paths(self) -> None:
        seed_dir = self.root / "seed_out"
        seal_ring_manifest(
            out_dir=seed_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        valid_ledger_bytes = (seed_dir / "vault_ledger.db").read_bytes()
        valid_key_bytes = (seed_dir / "vault_key.json").read_bytes()

        # Missing one artifact while the other is a regular file stays PENDING
        only_key_dir = self.root / "only_key"
        only_key_dir.mkdir()
        (only_key_dir / "vault_key.json").write_bytes(valid_key_bytes)
        self.assertEqual(
            evaluate_gate_3(only_key_dir, ring_dirs=(self.ring_dir,))["status"],
            "PENDING",
        )

        only_ledger_dir = self.root / "only_ledger"
        only_ledger_dir.mkdir()
        (only_ledger_dir / "vault_ledger.db").write_bytes(valid_ledger_bytes)
        self.assertEqual(
            evaluate_gate_3(only_ledger_dir, ring_dirs=(self.ring_dir,))["status"],
            "PENDING",
        )

        def _make_non_regular(path: Path, kind: str) -> None:
            if kind == "fifo":
                os.mkfifo(path)
            elif kind == "dir":
                path.mkdir()
            elif kind == "symlink":
                os.symlink(seed_dir / path.name, path)
            else:
                raise AssertionError(f"unexpected kind: {kind}")

        for target in ("ledger", "key"):
            for kind in ("fifo", "dir", "symlink"):
                for peer_present in (True, False):
                    label = f"{target}_{kind}_peer_{'present' if peer_present else 'missing'}"
                    with self.subTest(case=label):
                        case_dir = self.root / f"g3_{label}"
                        case_dir.mkdir()
                        ledger_path = case_dir / "vault_ledger.db"
                        key_path = case_dir / "vault_key.json"
                        if target == "ledger":
                            _make_non_regular(ledger_path, kind)
                            if peer_present:
                                key_path.write_bytes(valid_key_bytes)
                        else:
                            _make_non_regular(key_path, kind)
                            if peer_present:
                                ledger_path.write_bytes(valid_ledger_bytes)

                        g3 = evaluate_gate_3(case_dir, ring_dirs=(self.ring_dir,))
                        self.assertEqual(g3["status"], "FAIL", g3)


class TestUsbEvictionAndSingleFileTamperCheck(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="vault_usb_evict_test_")
        self.root = Path(self.tmp.name)
        self.out_dir = self.root / "out"
        self.ring_dir = self.root / "ring"
        self.usb_ring = self.root / "usb_ring"
        self.ring_dir.mkdir(parents=True, exist_ok=True)
        self.usb_ring.mkdir(parents=True, exist_ok=True)
        self.rfdb = self.root / "rf.db"
        self.hwrng = _create_fake_hwrng(self.root / "hwrng", size=16384)
        self.usb_state_path = self.root / "usb_pull_state.json"
        self.usb_eviction_secret = "test-usb-eviction-root-secret-0123456789abcdef"
        self.usb_eviction_key_path = self.root / "usb_pull_token"
        self.usb_eviction_key_path.write_text(
            self.usb_eviction_secret + "\n", encoding="utf-8"
        )
        os.chmod(self.usb_eviction_key_path, 0o600)

    def _write_signed_usb_state(self, evicted: list[str]) -> None:
        from deck import usb_pull

        usb_pull._update_state_ok(
            pulled=0,
            evicted=evicted,
            state_path=str(self.usb_state_path),
            out_dir=str(self.usb_ring),
            token=self.usb_eviction_secret,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _seed_usb_segments(
        self,
        count: int = 6,
        payload_size: int = 1024,
        max_epoch_bytes: int | None = None,
    ) -> list[tuple[str, Path]]:
        conn = sqlite3.connect(str(self.rfdb))
        created: list[tuple[str, Path]] = []
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS ring_manifest"
                "(path TEXT PRIMARY KEY, size INTEGER, sha TEXT, ts REAL)"
            )
            base_ts = 1760001000.0
            for idx in range(1, count + 1):
                raw_name = f"cap_{idx:03d}.dlf"
                payload = (f"USB-CAP-{idx:03d}-".encode("ascii") * (payload_size // 12 + 1))[:payload_size]
                fpath = self.usb_ring / raw_name
                fpath.write_bytes(payload)
                # Ensure deterministic ascending mtimes so enforce_cap evicts oldest first
                os.utime(fpath, (base_ts + idx * 10, base_ts + idx * 10))
                digest = hashlib.sha256(payload).hexdigest()
                conn.execute(
                    "INSERT OR REPLACE INTO ring_manifest VALUES(?,?,?,?)",
                    (f"usb__{raw_name}", len(payload), digest, base_ts + idx),
                )
                created.append((raw_name, fpath))
            conn.commit()
        finally:
            conn.close()

        res = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir, self.usb_ring),
            hwrng_path=self.hwrng,
            max_epoch_bytes=max_epoch_bytes,
        )
        self.assertEqual(res["state"], STATE_LIVE_VAULT_SEALED)
        self.assertEqual(res["sealed_new"], count)
        return created

    def test_multi_epoch_usb_eviction_via_enforce_cap_passes_verify_and_gates(
        self,
    ) -> None:
        from deck import usb_pull

        self._seed_usb_segments(count=6, payload_size=1024, max_epoch_bytes=600)
        ledger_path = self.out_dir / "vault_ledger.db"
        key_path = self.out_dir / "vault_key.json"
        conn_ep = sqlite3.connect(str(ledger_path))
        try:
            epoch_count = conn_ep.execute(
                "SELECT COUNT(DISTINCT epoch_id) FROM ledger_rows"
            ).fetchone()[0]
        finally:
            conn_ep.close()
        self.assertGreaterEqual(epoch_count, 3)

        # Evict oldest 3 USB segments using production enforce_cap() (keep 3 * 1024 bytes)
        evicted: list[str] = []
        kept_bytes, fits = usb_pull.enforce_cap(
            out_dir=str(self.usb_ring),
            cap=3 * 1024,
            reserve=0,
            evicted_out=evicted,
        )
        self.assertTrue(fits)
        self.assertEqual(kept_bytes, 3 * 1024)
        self.assertEqual(len(evicted), 3)
        self._write_signed_usb_state(evicted)
        state_before = self.usb_state_path.read_text(encoding="utf-8")

        ver = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir, self.usb_ring),
            check_files=True,
            usb_state_path=self.usb_state_path,
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertTrue(ver["passed"], ver)
        self.assertEqual(ver["errors"], [])
        self.assertEqual(ver["verified_count"], 6)
        self.assertEqual(ver["evicted_count"], 3)
        self.assertEqual(ver["live_verified_count"], 3)
        # Confirm usb_pull_state.json was not modified
        self.assertEqual(self.usb_state_path.read_text(encoding="utf-8"), state_before)

        # Gate 3 passes with evicted USB segments
        g3 = evaluate_gate_3(
            self.out_dir,
            ring_dirs=(self.ring_dir, self.usb_ring),
            check_files=True,
            usb_state_path=self.usb_state_path,
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertEqual(g3["status"], "PASS", g3)
        self.assertEqual(g3["verified_count"], 6)
        self.assertEqual(g3["evicted_count"], 3)
        self.assertEqual(g3["live_verified_count"], 3)

    def test_unexplained_missing_segment_and_missing_state_fail_closed(self) -> None:
        created = self._seed_usb_segments(count=5, payload_size=512)
        ledger_path = self.out_dir / "vault_ledger.db"
        key_path = self.out_dir / "vault_key.json"

        # Evict segment 1 legitimately, delete segment 2 without recording eviction
        created[0][1].unlink()
        created[1][1].unlink()
        self._write_signed_usb_state([created[0][0]])

        ver = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir, self.usb_ring),
            check_files=True,
            usb_state_path=self.usb_state_path,
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertFalse(ver["passed"])
        missing_errs = [e for e in ver["errors"] if e["err"] == "file_missing"]
        self.assertEqual(len(missing_errs), 1)
        self.assertEqual(missing_errs[0]["file_name"], f"usb__{created[1][0]}")
        self.assertEqual(ver["evicted_count"], 1)
        self.assertEqual(ver["live_verified_count"], 3)

        g3 = evaluate_gate_3(
            self.out_dir,
            ring_dirs=(self.ring_dir, self.usb_ring),
            check_files=True,
            usb_state_path=self.usb_state_path,
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertEqual(g3["status"], "FAIL")

        # Missing usb_state_path fails closed on all missing segments
        ver_no_state = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir, self.usb_ring),
            check_files=True,
            usb_state_path=self.root / "nonexistent_usb_state.json",
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertFalse(ver_no_state["passed"])
        missing_no_state = [
            e["file_name"] for e in ver_no_state["errors"] if e["err"] == "file_missing"
        ]
        self.assertEqual(len(missing_no_state), 2)
        self.assertEqual(ver_no_state["evicted_count"], 0)

        # Malformed JSON state file also fails closed
        bad_state = self.root / "corrupt_state.json"
        bad_state.write_text("{not valid json", encoding="utf-8")
        ver_bad = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir, self.usb_ring),
            check_files=True,
            usb_state_path=bad_state,
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertFalse(ver_bad["passed"])
        self.assertEqual(ver_bad["evicted_count"], 0)

    def test_all_evicted_requires_at_least_one_live_segment(self) -> None:
        created = self._seed_usb_segments(count=5, payload_size=512)
        evicted_names = []
        for raw_name, fpath in created:
            fpath.unlink()
            evicted_names.append(raw_name)
        self._write_signed_usb_state(evicted_names)

        ver = verify_ledger_and_files(
            ledger_path=self.out_dir / "vault_ledger.db",
            key_path=self.out_dir / "vault_key.json",
            ring_dirs=(self.ring_dir, self.usb_ring),
            check_files=True,
            usb_state_path=self.usb_state_path,
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertFalse(ver["passed"])
        self.assertEqual(ver["evicted_count"], 5)
        self.assertEqual(ver["live_verified_count"], 0)
        errs = [e["err"] for e in ver["errors"]]
        self.assertIn("no_live_segments", errs)

    def test_tampering_evicted_ledger_row_still_fails_crypto_checks(self) -> None:
        created = self._seed_usb_segments(count=5, payload_size=512)
        created[0][1].unlink()
        self._write_signed_usb_state([created[0][0]])

        ledger_path = self.out_dir / "vault_ledger.db"
        conn_t = sqlite3.connect(str(ledger_path))
        try:
            seq0, nonce = conn_t.execute(
                "SELECT seq, hwrng_nonce FROM ledger_rows ORDER BY seq ASC LIMIT 1"
            ).fetchone()
            bad_nonce = ("a" if nonce[0] != "a" else "b") + nonce[1:]
            conn_t.execute(
                "UPDATE ledger_rows SET hwrng_nonce = ? WHERE seq = ?",
                (bad_nonce, seq0),
            )
            conn_t.commit()
        finally:
            conn_t.close()

        ver = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=self.out_dir / "vault_key.json",
            ring_dirs=(self.ring_dir, self.usb_ring),
            check_files=True,
            usb_state_path=self.usb_state_path,
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertFalse(ver["passed"])
        errs = [e["err"] for e in ver["errors"]]
        self.assertIn("chain_hash_mismatch", errs)
        self.assertIn("signature_mismatch", errs)
        self.assertNotIn("file_missing", errs)
        # Tampered evicted row must NOT be counted in evicted_count
        self.assertEqual(ver["evicted_count"], 0)

    def test_single_file_tmp_copy_isolation_and_gate1_after_usb_eviction(self) -> None:
        created = self._seed_usb_segments(count=6, payload_size=1024)
        # Evict first 2 segments, leaving 4 live segments
        evicted_names = [created[0][0], created[1][0]]
        created[0][1].unlink()
        created[1][1].unlink()
        self._write_signed_usb_state(evicted_names)

        copied_ring_files: list[Path] = []
        real_copy = copy_regular_file_bounded

        def _spy_copy(src: str | Path, dst: str | Path, *args, **kwargs):
            copied = real_copy(src, dst, *args, **kwargs)
            src_path = Path(src)
            if src_path.parent in (self.ring_dir, self.usb_ring):
                copied_ring_files.append(src_path)
            return copied

        with mock.patch(
            "deck.lab.vault_sentinel.verify.copy_regular_file_bounded",
            side_effect=_spy_copy,
        ):
            report = run_tamper_detection_check(
                ledger_path=self.out_dir / "vault_ledger.db",
                key_path=self.out_dir / "vault_key.json",
                ring_dirs=(self.ring_dir, self.usb_ring),
                out_dir=self.out_dir,
                usb_state_path=self.usb_state_path,
                usb_eviction_key_path=self.usb_eviction_key_path,
            )

        # Exactly ONE live ring segment must be copied to /tmp
        self.assertEqual(len(copied_ring_files), 1, copied_ring_files)
        self.assertEqual(copied_ring_files[0].name, created[2][0])

        self.assertTrue(report["passed"], report)
        self.assertTrue(report["file_tamper_detected"], report)
        self.assertTrue(report["ledger_tamper_detected"], report)
        self.assertTrue(report["eviction_tamper_detected"], report)
        self.assertEqual(report["verified_segments"], 6)
        self.assertEqual(report["live_verified_segments"], 4)
        self.assertEqual(report["evicted_segments"], 2)
        file_errs = [e["err"] for e in report["file_tamper_errors"]]
        self.assertEqual(file_errs, ["file_sha_mismatch"])

        # Gate 1 passes with this tamper check report
        write_json_atomic(
            self.out_dir / "latest_probe.json",
            {
                "preflight": {
                    "hwrng": {"live_read_ok": True},
                    "debugfs": {"state": "DEBUGFS_READY"},
                    "ring_manifest": {"accessible": True},
                }
            },
        )
        g1 = evaluate_gate_1(
            self.out_dir, usb_eviction_key_path=self.usb_eviction_key_path
        )
        self.assertEqual(g1["status"], "PASS", g1)
        self.assertEqual(g1["verified_segments"], 6)

    def test_cli_usb_state_flag_for_verify_and_gates(self) -> None:
        created = self._seed_usb_segments(count=5, payload_size=512)
        created[0][1].unlink()
        self._write_signed_usb_state([created[0][0]])
        write_json_atomic(
            self.out_dir / "latest_probe.json",
            {
                "preflight": {
                    "hwrng": {"live_read_ok": True},
                    "debugfs": {"state": "DEBUGFS_READY"},
                    "ring_manifest": {"accessible": True},
                }
            },
        )
        write_json_atomic(
            self.out_dir / "latest_soak.json",
            {
                "status": "PASS",
                "elapsed_sec": 1205.0,
                "lab_cpu_pct": 0.4,
                "peak_total_rss_mb": 190.0,
                "polls": 1200,
                "trace_pipe_errors": 0,
                "oom_observable": True,
                "teardown": {"failed_paths": []},
                "enabled_after_teardown": 0,
                "new_oom_events": [],
            },
        )

        proc_verify = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "deck" / "lab" / "vault_sentinel" / "verify.py"),
                "--out-dir",
                str(self.out_dir),
                "--ring-dir",
                str(self.ring_dir),
                "--ring-dir",
                str(self.usb_ring),
                "--usb-state",
                str(self.usb_state_path),
                "--usb-eviction-key",
                str(self.usb_eviction_key_path),
                "--tamper-check",
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_verify.returncode, 0, proc_verify.stderr + proc_verify.stdout)
        v_out = json.loads(proc_verify.stdout)
        self.assertTrue(v_out["passed"])
        self.assertEqual(v_out["evicted_count"], 1)
        self.assertEqual(v_out["live_verified_count"], 4)
        self.assertTrue(v_out["tamper_check"]["passed"])
        self.assertTrue(v_out["tamper_check"]["eviction_tamper_detected"])

        proc_gates = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "deck" / "lab" / "vault_sentinel" / "gates.py"),
                "--out-dir",
                str(self.out_dir),
                "--ring-dir",
                str(self.ring_dir),
                "--ring-dir",
                str(self.usb_ring),
                "--usb-state",
                str(self.usb_state_path),
                "--usb-eviction-key",
                str(self.usb_eviction_key_path),
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_gates.returncode, 0, proc_gates.stderr + proc_gates.stdout)
        g_out = json.loads(proc_gates.stdout)
        self.assertTrue(g_out["graduation_ready"], g_out)
        self.assertEqual(g_out["gates"][0]["status"], "PASS")
        self.assertEqual(g_out["gates"][2]["status"], "PASS")

    def test_forged_and_unsigned_eviction_fail_verify_tamper_and_gate3(self) -> None:
        created = self._seed_usb_segments(count=5, payload_size=512)
        ledger_path = self.out_dir / "vault_ledger.db"
        key_path = self.out_dir / "vault_key.json"

        # Legitimately evict segment 0 and sign
        created[0][1].unlink()
        self._write_signed_usb_state([created[0][0]])

        # Attacker deletes segments 1..3 and appends them to usb_pull_state.json without valid HMAC
        for idx in (1, 2, 3):
            created[idx][1].unlink()
        tampered = json.loads(self.usb_state_path.read_text(encoding="utf-8"))
        tampered["evicted"] = [created[i][0] for i in range(4)]
        self.usb_state_path.write_text(json.dumps(tampered), encoding="utf-8")

        ver = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir, self.usb_ring),
            check_files=True,
            usb_state_path=self.usb_state_path,
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertFalse(ver["passed"])
        self.assertEqual(ver["evicted_count"], 0)
        err_codes = [e["err"] for e in ver["errors"]]
        self.assertIn("eviction_sig_invalid", err_codes)
        self.assertEqual(err_codes.count("file_missing"), 4)

        tamper = run_tamper_detection_check(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir, self.usb_ring),
            out_dir=self.out_dir,
            usb_state_path=self.usb_state_path,
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertFalse(tamper["passed"])
        self.assertEqual(tamper["reason"], "baseline_verification_failed")

        g3 = evaluate_gate_3(
            self.out_dir,
            ring_dirs=(self.ring_dir, self.usb_ring),
            check_files=True,
            usb_state_path=self.usb_state_path,
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertEqual(g3["status"], "FAIL")

        # Unsigned legacy usb_pull_state.json with non-empty evicted also fails closed
        self.usb_state_path.write_text(
            json.dumps({"status": "ok", "evicted": [created[i][0] for i in range(4)]}),
            encoding="utf-8",
        )
        ver_legacy = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir, self.usb_ring),
            check_files=True,
            usb_state_path=self.usb_state_path,
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertFalse(ver_legacy["passed"])
        self.assertEqual(ver_legacy["evicted_count"], 0)
        legacy_codes = [e["err"] for e in ver_legacy["errors"]]
        self.assertIn("eviction_sig_invalid", legacy_codes)
        self.assertEqual(legacy_codes.count("file_missing"), 4)

    def test_untrusted_eviction_key_and_symlink_state_fail_closed(self) -> None:
        created = self._seed_usb_segments(count=5, payload_size=512)
        ledger_path = self.out_dir / "vault_ledger.db"
        key_path = self.out_dir / "vault_key.json"
        created[0][1].unlink()
        self._write_signed_usb_state([created[0][0]])

        # 1. Read-only owner mode 0400 passes
        os.chmod(self.usb_eviction_key_path, 0o400)
        ver_0400 = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir, self.usb_ring),
            check_files=True,
            usb_state_path=self.usb_state_path,
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertTrue(ver_0400["passed"], ver_0400)
        self.assertEqual(ver_0400["evicted_count"], 1)

        # 2. Group-readable key file (0640) fails closed with eviction_key_untrusted
        os.chmod(self.usb_eviction_key_path, 0o640)
        ver_group = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir, self.usb_ring),
            check_files=True,
            usb_state_path=self.usb_state_path,
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertFalse(ver_group["passed"])
        self.assertEqual(ver_group["evicted_count"], 0)
        self.assertIn("eviction_key_untrusted", [e["err"] for e in ver_group["errors"]])
        os.chmod(self.usb_eviction_key_path, 0o600)

        # 3. Symlinked key file fails closed with eviction_key_untrusted
        sym_key = self.root / "sym_eviction_key"
        os.symlink(self.usb_eviction_key_path, sym_key)
        ver_sym_key = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir, self.usb_ring),
            check_files=True,
            usb_state_path=self.usb_state_path,
            usb_eviction_key_path=sym_key,
        )
        self.assertFalse(ver_sym_key["passed"])
        self.assertEqual(ver_sym_key["evicted_count"], 0)
        self.assertIn("eviction_key_untrusted", [e["err"] for e in ver_sym_key["errors"]])

        # 4. Missing key file fails closed with eviction_key_untrusted
        ver_missing_key = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir, self.usb_ring),
            check_files=True,
            usb_state_path=self.usb_state_path,
            usb_eviction_key_path=self.root / "nonexistent_key",
        )
        self.assertFalse(ver_missing_key["passed"])
        self.assertEqual(ver_missing_key["evicted_count"], 0)
        self.assertIn(
            "eviction_key_untrusted", [e["err"] for e in ver_missing_key["errors"]]
        )

        # 5. Symlinked usb_pull_state.json fails closed
        sym_state = self.root / "sym_usb_state.json"
        os.symlink(self.usb_state_path, sym_state)
        ver_sym_state = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir, self.usb_ring),
            check_files=True,
            usb_state_path=sym_state,
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertFalse(ver_sym_state["passed"])
        self.assertEqual(ver_sym_state["evicted_count"], 0)
        self.assertIn(
            "eviction_sig_invalid", [e["err"] for e in ver_sym_state["errors"]]
        )

    def test_gate1_fails_when_eviction_tamper_not_detected(self) -> None:
        write_json_atomic(
            self.out_dir / "latest_probe.json",
            {
                "preflight": {
                    "hwrng": {"live_read_ok": True},
                    "debugfs": {"state": "DEBUGFS_READY"},
                    "ring_manifest": {"accessible": True},
                }
            },
        )
        write_json_atomic(
            self.out_dir / "latest_tamper_check.json",
            {
                "passed": True,
                "verified_segments": 5,
                "live_verified_segments": 5,
                "file_tamper_detected": True,
                "ledger_tamper_detected": True,
                "eviction_tamper_detected": False,
            },
        )
        g1 = evaluate_gate_1(self.out_dir)
        self.assertEqual(g1["status"], "FAIL")
        self.assertIn("forged USB eviction tamper not detected", g1["reason"])

    def test_usb_pull_daemon_ticks_do_not_launder_forged_or_stripped_evictions_for_gate3(
        self,
    ) -> None:
        from deck import usb_pull

        created = self._seed_usb_segments(count=5, payload_size=512)
        ledger_path = self.out_dir / "vault_ledger.db"
        key_path = self.out_dir / "vault_key.json"

        # Attacker deletes a sealed USB capture and writes forged eviction state
        victim_name, victim_path = created[0]
        victim_path.unlink()

        for label, tampered_payload in (
            (
                "forged_sig",
                {
                    "ts": "2026-01-01T00:00:00+0000",
                    "status": "ok",
                    "pulled": 0,
                    "files": 4,
                    "evicted": [victim_name],
                    "eviction_sig_version": usb_pull.EVICTION_SIG_VERSION,
                    "eviction_sig": "0" * 64,
                },
            ),
            (
                "stripped_sig",
                {
                    "ts": "2026-01-01T00:00:00+0000",
                    "status": "ok",
                    "pulled": 0,
                    "files": 4,
                    "evicted": [victim_name],
                },
            ),
        ):
            with self.subTest(case=label):
                self.usb_state_path.write_text(
                    json.dumps(tampered_payload), encoding="utf-8"
                )

                # Baseline before daemon ticks fails closed
                ver_before = verify_ledger_and_files(
                    ledger_path=ledger_path,
                    key_path=key_path,
                    ring_dirs=(self.ring_dir, self.usb_ring),
                    check_files=True,
                    usb_state_path=self.usb_state_path,
                    usb_eviction_key_path=self.usb_eviction_key_path,
                )
                self.assertFalse(ver_before["passed"], ver_before)
                self.assertIn(
                    "eviction_sig_invalid",
                    [e["err"] for e in ver_before["errors"]],
                )

                # Simulate repeated daemon ticks across channel_down, auth_unconfigured, and ok paths
                with self.assertLogs("usb_pull", level="WARNING"):
                    usb_pull._update_state_channel_down(
                        state_path=str(self.usb_state_path),
                        out_dir=str(self.usb_ring),
                        token=self.usb_eviction_secret,
                    )
                    usb_pull._update_state_auth_unconfigured(
                        state_path=str(self.usb_state_path),
                        out_dir=str(self.usb_ring),
                        token=self.usb_eviction_secret,
                    )
                    usb_pull._update_state_ok(
                        pulled=0,
                        newly_evicted=[],
                        state_path=str(self.usb_state_path),
                        out_dir=str(self.usb_ring),
                        token=self.usb_eviction_secret,
                    )

                # Verification and Gate 3 must remain FAIL with eviction_sig_invalid + file_missing
                ver_after = verify_ledger_and_files(
                    ledger_path=ledger_path,
                    key_path=key_path,
                    ring_dirs=(self.ring_dir, self.usb_ring),
                    check_files=True,
                    usb_state_path=self.usb_state_path,
                    usb_eviction_key_path=self.usb_eviction_key_path,
                )
                self.assertFalse(ver_after["passed"], ver_after)
                err_codes = [e["err"] for e in ver_after["errors"]]
                self.assertIn("eviction_sig_invalid", err_codes, ver_after)
                self.assertIn("file_missing", err_codes, ver_after)

                g3 = evaluate_gate_3(
                    self.out_dir,
                    ring_dirs=(self.ring_dir, self.usb_ring),
                    check_files=True,
                    usb_state_path=self.usb_state_path,
                    usb_eviction_key_path=self.usb_eviction_key_path,
                )
                self.assertEqual(g3["status"], "FAIL", g3)

    def test_legitimate_enforce_cap_eviction_survives_ticks_and_passes_gate3(self) -> None:
        from deck import usb_pull

        created = self._seed_usb_segments(count=5, payload_size=512)
        ledger_path = self.out_dir / "vault_ledger.db"
        key_path = self.out_dir / "vault_key.json"

        evicted_names: list[str] = []
        _kept, ok = usb_pull.enforce_cap(
            str(self.usb_ring),
            cap=4 * 512,
            reserve=0,
            evicted_out=evicted_names,
        )
        self.assertTrue(ok)
        self.assertEqual(evicted_names, [created[0][0]])

        usb_pull._update_state_ok(
            pulled=1,
            newly_evicted=evicted_names,
            state_path=str(self.usb_state_path),
            out_dir=str(self.usb_ring),
            token=self.usb_eviction_secret,
        )
        # Subsequent channel_down and clean ok ticks preserve valid signature
        usb_pull._update_state_channel_down(
            state_path=str(self.usb_state_path),
            out_dir=str(self.usb_ring),
            token=self.usb_eviction_secret,
        )
        usb_pull._update_state_ok(
            pulled=0,
            newly_evicted=[],
            state_path=str(self.usb_state_path),
            out_dir=str(self.usb_ring),
            token=self.usb_eviction_secret,
        )

        ver = verify_ledger_and_files(
            ledger_path=ledger_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir, self.usb_ring),
            check_files=True,
            usb_state_path=self.usb_state_path,
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertTrue(ver["passed"], ver)
        self.assertEqual(ver["evicted_count"], 1)

        g3 = evaluate_gate_3(
            self.out_dir,
            ring_dirs=(self.ring_dir, self.usb_ring),
            check_files=True,
            usb_state_path=self.usb_state_path,
            usb_eviction_key_path=self.usb_eviction_key_path,
        )
        self.assertEqual(g3["status"], "PASS", g3)

    def test_tamper_check_and_gates_fail_closed_for_missing_0640_and_symlink_eviction_keys(
        self,
    ) -> None:
        self._seed_usb_segments(count=5, payload_size=512)
        ledger_path = self.out_dir / "vault_ledger.db"
        key_path = self.out_dir / "vault_key.json"
        # Empty evicted list in usb_pull_state.json (no evicted entries)
        write_json_atomic(self.usb_state_path, {"status": "ok", "evicted": []})
        write_json_atomic(
            self.out_dir / "latest_probe.json",
            {
                "preflight": {
                    "hwrng": {"live_read_ok": True},
                    "debugfs": {"state": "DEBUGFS_READY"},
                    "ring_manifest": {"accessible": True},
                }
            },
        )
        write_json_atomic(
            self.out_dir / "latest_soak.json",
            {
                "status": "PASS",
                "elapsed_sec": 1205.0,
                "lab_cpu_pct": 0.4,
                "peak_total_rss_mb": 180.0,
                "polls": 1200,
                "trace_pipe_errors": 0,
                "oom_observable": True,
                "teardown": {"failed_paths": []},
                "enabled_after_teardown": 0,
                "new_oom_events": [],
            },
        )

        # Valid 0600 and 0400 keys pass tamper check with eviction_sig_invalid and never leak secret
        for mode in (0o600, 0o400):
            with self.subTest(valid_mode=oct(mode)):
                os.chmod(self.usb_eviction_key_path, mode)
                report = run_tamper_detection_check(
                    ledger_path=ledger_path,
                    key_path=key_path,
                    ring_dirs=(self.ring_dir, self.usb_ring),
                    out_dir=self.out_dir,
                    usb_state_path=self.usb_state_path,
                    usb_eviction_key_path=self.usb_eviction_key_path,
                )
                self.assertTrue(report["passed"], report)
                self.assertTrue(report["eviction_tamper_detected"], report)
                self.assertTrue(report["eviction_key_trusted"], report)
                self.assertIsNone(report["eviction_key_error"])
                err_codes = [e["err"] for e in report["eviction_tamper_errors"]]
                self.assertIn("eviction_sig_invalid", err_codes)
                self.assertNotIn("eviction_key_untrusted", err_codes)
                tamper_text = (self.out_dir / "latest_tamper_check.json").read_text(
                    encoding="utf-8"
                )
                self.assertNotIn(self.usb_eviction_secret, tamper_text)
                g1 = evaluate_gate_1(
                    self.out_dir, usb_eviction_key_path=self.usb_eviction_key_path
                )
                self.assertEqual(g1["status"], "PASS", g1)
                self.assertNotIn(self.usb_eviction_secret, json.dumps(g1))
        os.chmod(self.usb_eviction_key_path, 0o600)

        # Prepare untrusted key variants: missing, 0640, and symlinked
        missing_key = self.root / "nonexistent_eviction_key"
        mode_0640_key = self.root / "group_readable_eviction_key"
        mode_0640_key.write_text(self.usb_eviction_secret + "\n", encoding="utf-8")
        os.chmod(mode_0640_key, 0o640)
        symlink_key = self.root / "symlink_eviction_key"
        os.symlink(self.usb_eviction_key_path, symlink_key)

        bad_key_cases = [
            ("missing", missing_key, "missing eviction key"),
            ("mode_0640", mode_0640_key, "untrusted eviction key permissions"),
            ("symlink", symlink_key, "refusing symlink eviction key"),
        ]
        for label, bad_key, expected_reason_substr in bad_key_cases:
            with self.subTest(bad_key=label):
                # 1. Even with a previously valid latest_tamper_check.json, Gate 1 and
                #    evaluate_all_gates MUST fail closed on an untrusted key path.
                valid_tamper = run_tamper_detection_check(
                    ledger_path=ledger_path,
                    key_path=key_path,
                    ring_dirs=(self.ring_dir, self.usb_ring),
                    out_dir=self.out_dir,
                    usb_state_path=self.usb_state_path,
                    usb_eviction_key_path=self.usb_eviction_key_path,
                )
                self.assertTrue(valid_tamper["passed"], valid_tamper)

                g1_bad = evaluate_gate_1(self.out_dir, usb_eviction_key_path=bad_key)
                self.assertEqual(g1_bad["status"], "FAIL", g1_bad)
                self.assertIn(expected_reason_substr, g1_bad["reason"])
                self.assertNotIn(self.usb_eviction_secret, json.dumps(g1_bad))

                all_gates_bad = evaluate_all_gates(
                    out_dir=self.out_dir,
                    ring_dirs=(self.ring_dir, self.usb_ring),
                    usb_state_path=self.usb_state_path,
                    usb_eviction_key_path=bad_key,
                )
                self.assertFalse(all_gates_bad["graduation_ready"], all_gates_bad)
                self.assertEqual(all_gates_bad["gates"][0]["status"], "FAIL")
                self.assertIn(expected_reason_substr, all_gates_bad["gates"][0]["reason"])
                self.assertEqual(all_gates_bad["gates"][3]["status"], "BLOCKED")

                # 2. run_tamper_detection_check itself MUST fail closed with
                #    passed=False, eviction_tamper_detected=False, and eviction_key_untrusted.
                bad_report = run_tamper_detection_check(
                    ledger_path=ledger_path,
                    key_path=key_path,
                    ring_dirs=(self.ring_dir, self.usb_ring),
                    out_dir=self.out_dir,
                    usb_state_path=self.usb_state_path,
                    usb_eviction_key_path=bad_key,
                )
                self.assertFalse(bad_report["passed"], bad_report)
                self.assertFalse(bad_report["eviction_tamper_detected"], bad_report)
                self.assertFalse(bad_report["eviction_key_trusted"], bad_report)
                self.assertIsInstance(bad_report["eviction_key_error"], str)
                self.assertIn(expected_reason_substr, bad_report["eviction_key_error"])
                self.assertIn(expected_reason_substr, bad_report["reason"])
                bad_err_codes = [e["err"] for e in bad_report["eviction_tamper_errors"]]
                self.assertIn("eviction_key_untrusted", bad_err_codes)
                self.assertNotIn("eviction_sig_invalid", bad_err_codes)
                self.assertNotIn(self.usb_eviction_secret, json.dumps(bad_report))

                # 3. evaluate_all_gates with this bad tamper report and bad key also fails
                all_gates_after = evaluate_all_gates(
                    out_dir=self.out_dir,
                    ring_dirs=(self.ring_dir, self.usb_ring),
                    usb_state_path=self.usb_state_path,
                    usb_eviction_key_path=bad_key,
                )
                self.assertFalse(all_gates_after["graduation_ready"], all_gates_after)
                self.assertEqual(all_gates_after["gates"][0]["status"], "FAIL")

    def test_gate1_fails_against_stale_tamper_report_lacking_verified_hmac_failure(
        self,
    ) -> None:
        write_json_atomic(
            self.out_dir / "latest_probe.json",
            {
                "preflight": {
                    "hwrng": {"live_read_ok": True},
                    "debugfs": {"state": "DEBUGFS_READY"},
                    "ring_manifest": {"accessible": True},
                }
            },
        )
        base_stale_tamper = {
            "passed": True,
            "verified_segments": 5,
            "live_verified_segments": 5,
            "file_tamper_detected": True,
            "ledger_tamper_detected": True,
            "eviction_tamper_detected": True,
        }
        stale_cases = [
            (
                "contains_eviction_key_untrusted",
                {
                    **base_stale_tamper,
                    "eviction_tamper_errors": [
                        {
                            "file": "usb_pull_state.json",
                            "line": 0,
                            "err": "eviction_key_untrusted",
                            "detail": "missing eviction key",
                        }
                    ],
                },
                "eviction_key_untrusted",
            ),
            (
                "missing_eviction_sig_invalid",
                {
                    **base_stale_tamper,
                    "eviction_tamper_errors": [],
                },
                "missing eviction_sig_invalid",
            ),
            (
                "missing_eviction_tamper_errors_field",
                dict(base_stale_tamper),
                "missing eviction_tamper_errors",
            ),
            (
                "both_untrusted_and_sig_invalid",
                {
                    **base_stale_tamper,
                    "eviction_tamper_errors": [
                        {"err": "eviction_sig_invalid"},
                        {"err": "eviction_key_untrusted"},
                    ],
                },
                "eviction_key_untrusted",
            ),
            (
                "eviction_key_trusted_false",
                {
                    **base_stale_tamper,
                    "eviction_key_trusted": False,
                    "eviction_key_error": "untrusted eviction key permissions",
                    "eviction_tamper_errors": [{"err": "eviction_sig_invalid"}],
                },
                "tamper report recorded untrusted eviction key",
            ),
        ]
        for label, payload, expected_substr in stale_cases:
            with self.subTest(stale_case=label):
                write_json_atomic(self.out_dir / "latest_tamper_check.json", payload)
                g1 = evaluate_gate_1(
                    self.out_dir, usb_eviction_key_path=self.usb_eviction_key_path
                )
                self.assertEqual(g1["status"], "FAIL", g1)
                self.assertIn(expected_substr, g1["reason"], g1)

    def test_copy_regular_file_bounded_symlink_fifo_and_max_bytes(self) -> None:
        src = self.root / "payload.bin"
        payload = bytes(range(256)) * 1024  # 256 KiB
        src.write_bytes(payload)

        # Binary mode on open_regular_readonly returns exact bytes
        with open_regular_readonly(src, binary=True) as fh:
            self.assertEqual(fh.read(), payload)

        # Regular bounded copy succeeds and returns exact byte count
        dst = self.root / "copied.bin"
        copied = copy_regular_file_bounded(src, dst, max_bytes=len(payload), chunk_size=4096)
        self.assertEqual(copied, len(payload))
        self.assertEqual(dst.read_bytes(), payload)

        # Symlink source is rejected with ELOOP and does not create dst
        sym_src = self.root / "sym_src.bin"
        sym_src.symlink_to(src)
        sym_dst = self.root / "sym_dst.bin"
        with self.assertRaises(OSError) as sym_ctx:
            copy_regular_file_bounded(sym_src, sym_dst)
        self.assertEqual(sym_ctx.exception.errno, errno.ELOOP)
        self.assertFalse(sym_dst.exists())

        # Symlink destination is rejected with ELOOP
        other_target = self.root / "other_target.bin"
        other_target.write_bytes(b"original")
        sym_out = self.root / "sym_out.bin"
        sym_out.symlink_to(other_target)
        with self.assertRaises(OSError) as sym_out_ctx:
            copy_regular_file_bounded(src, sym_out)
        self.assertEqual(sym_out_ctx.exception.errno, errno.ELOOP)
        self.assertEqual(other_target.read_bytes(), b"original")

        # FIFO source is rejected with EINVAL without blocking
        fifo_src = self.root / "fifo_src.bin"
        os.mkfifo(fifo_src)
        fifo_dst = self.root / "fifo_dst.bin"
        t0 = time.monotonic()
        with self.assertRaises(OSError) as fifo_ctx:
            copy_regular_file_bounded(fifo_src, fifo_dst)
        elapsed = time.monotonic() - t0
        self.assertEqual(fifo_ctx.exception.errno, errno.EINVAL)
        self.assertLess(elapsed, 2.0)
        self.assertFalse(fifo_dst.exists())

        # Oversized source rejected via fstat pre-check without leaving dst
        over_dst = self.root / "over_dst.bin"
        with self.assertRaises(ValueError):
            copy_regular_file_bounded(src, over_dst, max_bytes=len(payload) - 1, chunk_size=4096)
        self.assertFalse(over_dst.exists())

        # File growing past max_bytes mid-stream unlinks partial dst and raises ValueError
        grow_dst = self.root / "grow_dst.bin"
        real_fstat = os.fstat

        def _small_src_fstat(fd: int):
            st = real_fstat(fd)
            if st.st_size == len(payload):
                return os.stat_result(
                    (
                        st.st_mode,
                        st.st_ino,
                        st.st_dev,
                        st.st_nlink,
                        st.st_uid,
                        st.st_gid,
                        4096,
                        st.st_atime,
                        st.st_mtime,
                        st.st_ctime,
                    )
                )
            return st

        with mock.patch("deck.lab.vault_sentinel.io_utils.os.fstat", side_effect=_small_src_fstat):
            with self.assertRaises(ValueError):
                copy_regular_file_bounded(src, grow_dst, max_bytes=8192, chunk_size=4096)
        self.assertFalse(grow_dst.exists())

    def test_tamper_check_streaming_memory_bound_on_multimegabyte_segment(self) -> None:
        seg_size = 8 * 1024 * 1024  # 8 MiB
        self._seed_usb_segments(count=1, payload_size=seg_size)

        tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            report = run_tamper_detection_check(
                ledger_path=self.out_dir / "vault_ledger.db",
                key_path=self.out_dir / "vault_key.json",
                ring_dirs=(self.ring_dir, self.usb_ring),
                out_dir=self.out_dir,
                usb_state_path=self.usb_state_path,
                usb_eviction_key_path=self.usb_eviction_key_path,
            )
            _cur, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        self.assertTrue(report["passed"], report)
        self.assertTrue(report["file_tamper_detected"], report)
        self.assertTrue(report["ledger_tamper_detected"], report)
        self.assertTrue(report["eviction_tamper_detected"], report)
        # Peak Python heap must stay far below the 8 MiB segment size
        self.assertLess(
            peak,
            2 * 1024 * 1024,
            f"tracemalloc peak {peak} bytes exceeded 2 MiB bound on {seg_size}-byte segment",
        )

    def test_tamper_check_skips_empty_symlink_and_fifo_candidates(self) -> None:
        created = self._seed_usb_segments(count=4, payload_size=1024)
        # Replace segment 0 with an empty file, seal a fresh ledger including it
        empty_seg = self.usb_ring / "seg_0000_empty.dlf"
        empty_seg.write_bytes(b"")
        # Rebuild ledger with: [empty, seg1, seg2, seg3]
        for p in (
            self.out_dir / "vault_ledger.db",
            *sqlite_sidecar_paths(self.out_dir / "vault_ledger.db"),
        ):
            if p.exists() or p.is_symlink():
                p.unlink()
        (self.out_dir / "vault_key.json").unlink()
        rfdb = self.root / "rf_edge.db"
        conn = sqlite3.connect(str(rfdb))
        try:
            conn.execute(
                "CREATE TABLE ring_manifest(path TEXT PRIMARY KEY, size INTEGER, sha TEXT, ts REAL)"
            )
            ordered = [
                ("seg_0000_empty.dlf", empty_seg),
                (created[0][0], created[0][1]),
                (created[1][0], created[1][1]),
                (created[2][0], created[2][1]),
            ]
            for idx, (fname, fpath) in enumerate(ordered):
                data = fpath.read_bytes()
                sha = hashlib.sha256(data).hexdigest()
                conn.execute(
                    "INSERT INTO ring_manifest(path, size, sha, ts) VALUES (?, ?, ?, ?)",
                    (f"usb__{fname}", len(data), sha, 1700000000.0 + idx),
                )
            conn.commit()
        finally:
            conn.close()

        seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=rfdb,
            ring_dirs=(self.ring_dir, self.usb_ring),
            hwrng_path=self.hwrng,
        )

        # Simulate a post-baseline TOCTOU swap: created[0] becomes a symlink,
        # created[1] becomes a FIFO, while created[2] remains a valid regular segment.
        real_verify = verify_ledger_and_files
        swapped = False
        seg0_backup = created[0][1].read_bytes()
        seg1_backup = created[1][1].read_bytes()
        target_outside = self.root / "outside_target.dlf"
        target_outside.write_bytes(seg0_backup)

        def _verify_then_swap(*args, **kwargs):
            nonlocal swapped
            res = real_verify(*args, **kwargs)
            if not swapped:
                swapped = True
                created[0][1].unlink()
                created[0][1].symlink_to(target_outside)
                created[1][1].unlink()
                os.mkfifo(created[1][1])
            return res

        t0 = time.monotonic()
        with mock.patch(
            "deck.lab.vault_sentinel.verify.verify_ledger_and_files",
            side_effect=_verify_then_swap,
        ):
            report = run_tamper_detection_check(
                ledger_path=self.out_dir / "vault_ledger.db",
                key_path=self.out_dir / "vault_key.json",
                ring_dirs=(self.ring_dir, self.usb_ring),
                out_dir=self.out_dir,
                usb_state_path=self.usb_state_path,
                usb_eviction_key_path=self.usb_eviction_key_path,
            )
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 5.0)
        # Tamper detection on created[2] still succeeded without blocking on FIFO or following symlink
        self.assertTrue(report["file_tamper_detected"], report)
        file_errs = [e for e in report["file_tamper_errors"] if e.get("err") == "file_sha_mismatch"]
        self.assertEqual(len(file_errs), 1, report["file_tamper_errors"])
        self.assertEqual(file_errs[0]["file_name"], f"usb__{created[2][0]}")
        # Restore backup bytes so tearDown stays tidy
        created[0][1].unlink()
        created[0][1].write_bytes(seg0_backup)
        created[1][1].unlink()
        created[1][1].write_bytes(seg1_backup)


class TestSqliteWalLedgerAndFailClosedChecks(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="vault_sqlite_wal_test_")
        self.root = Path(self.tmp.name)
        self.out_dir = self.root / "out"
        self.ring_dir = self.root / "ring"
        self.rfdb = self.root / "rf.db"
        self.hwrng = _create_fake_hwrng(self.root / "hwrng", size=65536)
        _create_rfdb_with_segments(self.rfdb, self.ring_dir, count=6)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_sqlite_wal_mode_and_multi_epoch_verification(self) -> None:
        res = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
            max_epoch_bytes=600,
        )
        self.assertEqual(res["state"], STATE_LIVE_VAULT_SEALED, res)
        self.assertEqual(res["sealed_new"], 6)

        db_path = self.out_dir / "vault_ledger.db"
        key_path = self.out_dir / "vault_key.json"
        self.assertTrue(db_path.is_file())
        self.assertFalse((self.out_dir / "vault_ledger.jsonl").exists())

        conn = sqlite3.connect(str(db_path))
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(str(mode).lower(), "wal")
            epoch_count = conn.execute(
                "SELECT COUNT(DISTINCT epoch_id) FROM ledger_rows"
            ).fetchone()[0]
            ckpt_count = conn.execute(
                "SELECT COUNT(*) FROM ledger_rows WHERE row_type = ?",
                (CHECKPOINT_ROW_TYPE,),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertGreaterEqual(epoch_count, 2)
        self.assertEqual(ckpt_count, epoch_count - 1)

        ver = verify_ledger_and_files(
            ledger_path=db_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir,),
            check_files=True,
        )
        self.assertTrue(ver["passed"], ver)
        self.assertEqual(ver["verified_count"], 6)
        self.assertEqual(ver["errors"], [])

        g3 = evaluate_gate_3(self.out_dir, ring_dirs=(self.ring_dir,))
        self.assertEqual(g3["status"], "PASS", g3)

    def test_symlink_rejection_on_db_sidecars_key_and_export(self) -> None:
        res = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(res["state"], STATE_LIVE_VAULT_SEALED)
        db_path = self.out_dir / "vault_ledger.db"
        key_path = self.out_dir / "vault_key.json"

        # 1. Symlinked SQLite sidecars (valid target & dangling) fail verify, seal, and Gate 3
        dummy_target = self.root / "dummy_sidecar_target"
        dummy_target.write_bytes(b"sidecar")
        for sidecar_path in sqlite_sidecar_paths(db_path):
            for dangling in (False, True):
                label = f"{sidecar_path.name}_{'dangling' if dangling else 'target'}"
                with self.subTest(case=label):
                    if sidecar_path.exists() or sidecar_path.is_symlink():
                        sidecar_path.unlink()
                    target = (
                        self.root / f"nonexistent_{sidecar_path.name}"
                        if dangling
                        else dummy_target
                    )
                    os.symlink(target, sidecar_path)
                    try:
                        ver = verify_ledger_and_files(
                            ledger_path=db_path,
                            key_path=key_path,
                            ring_dirs=(self.ring_dir,),
                        )
                        self.assertFalse(ver["passed"], ver)
                        self.assertIn(
                            "symlink_rejected", [e["err"] for e in ver["errors"]]
                        )

                        seal_bad = seal_ring_manifest(
                            out_dir=self.out_dir,
                            rfdb_path=self.rfdb,
                            ring_dirs=(self.ring_dir,),
                            hwrng_path=self.hwrng,
                        )
                        self.assertEqual(
                            seal_bad["state"], STATE_DEGRADED_LEDGER_CORRUPT, seal_bad
                        )
                        self.assertEqual(seal_bad["error"]["err"], "symlink_rejected")

                        g3 = evaluate_gate_3(self.out_dir, ring_dirs=(self.ring_dir,))
                        self.assertEqual(g3["status"], "FAIL", g3)
                    finally:
                        sidecar_path.unlink()

        # 2. Symlinked vault_ledger.db (valid & dangling) fails closed
        db_backup = self.root / "db_backup.db"
        shutil.copy2(db_path, db_backup)
        for dangling in (False, True):
            with self.subTest(case=f"db_symlink_{dangling}"):
                db_path.unlink()
                os.symlink(
                    self.root / "missing_db_target.db" if dangling else db_backup,
                    db_path,
                )
                ver = verify_ledger_and_files(
                    ledger_path=db_path,
                    key_path=key_path,
                    ring_dirs=(self.ring_dir,),
                )
                self.assertFalse(ver["passed"], ver)
                self.assertIn("symlink_rejected", [e["err"] for e in ver["errors"]])
                g3 = evaluate_gate_3(self.out_dir, ring_dirs=(self.ring_dir,))
                self.assertEqual(g3["status"], "FAIL", g3)
        db_path.unlink()
        shutil.copy2(db_backup, db_path)

        # 3. Symlinked export destination fails closed without overwriting target
        victim = self.root / "victim.jsonl"
        victim.write_text("DO_NOT_OVERWRITE\n", encoding="utf-8")
        sym_export = self.root / "sym_export.jsonl"
        os.symlink(victim, sym_export)
        with self.assertRaises(OSError):
            export_ledger_to_jsonl(db_path, sym_export)
        self.assertEqual(victim.read_text(encoding="utf-8"), "DO_NOT_OVERWRITE\n")

        # 4. Orphaned -wal sidecar without vault_ledger.db fails Gate 3 (not PENDING)
        orphan_dir = self.root / "orphan_wal_out"
        orphan_dir.mkdir()
        shutil.copy2(key_path, orphan_dir / "vault_key.json")
        (orphan_dir / "vault_ledger.db-wal").write_bytes(b"orphaned wal bytes")
        g3_orphan = evaluate_gate_3(orphan_dir, ring_dirs=(self.ring_dir,))
        self.assertEqual(g3_orphan["status"], "FAIL", g3_orphan)

    def test_epoch_boundary_crash_rollback_is_atomic(self) -> None:
        # Seal 2 segments first in epoch 1
        db_init = self.root / "rf_init.db"
        _create_rfdb_with_segments(db_init, self.ring_dir, count=2)
        res1 = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=db_init,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(res1["state"], STATE_LIVE_VAULT_SEALED)
        self.assertEqual(res1["sealed_new"], 2)

        db_path = self.out_dir / "vault_ledger.db"
        key_path = self.out_dir / "vault_key.json"

        # Install a SQLite trigger that aborts right AFTER the epoch-2 checkpoint
        # row is inserted (when the epoch-2 segment row is inserted in the same txn).
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                """
                CREATE TRIGGER abort_epoch2_segment
                BEFORE INSERT ON ledger_rows
                WHEN NEW.row_type = 'segment' AND NEW.epoch_id > 1
                BEGIN
                    SELECT RAISE(ABORT, 'simulated_crash_after_checkpoint');
                END
                """
            )
            conn.commit()
        finally:
            conn.close()

        # Seal with max_epoch_bytes=1 to force epoch rollover; trigger aborts mid-txn
        res_crash = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
            max_epoch_bytes=1,
        )
        self.assertEqual(res_crash["state"], STATE_DEGRADED_LEDGER_CORRUPT, res_crash)
        self.assertEqual(res_crash["error"]["err"], "database_corrupt")

        # Both checkpoint and segment must have rolled back atomically
        conn = sqlite3.connect(str(db_path))
        try:
            rows = conn.execute(
                "SELECT seq, epoch_id, row_type FROM ledger_rows ORDER BY seq"
            ).fetchall()
            conn.execute("DROP TRIGGER abort_epoch2_segment")
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(rows, [(1, 1, "segment"), (2, 1, "segment")])

        ver_after_crash = verify_ledger_and_files(
            ledger_path=db_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir,),
            check_files=True,
        )
        self.assertTrue(ver_after_crash["passed"], ver_after_crash)
        self.assertEqual(ver_after_crash["verified_count"], 2)

        # Next sealing run succeeds cleanly with valid checkpoint linkage
        res_recover = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
            max_epoch_bytes=600,
        )
        self.assertEqual(res_recover["state"], STATE_LIVE_VAULT_SEALED, res_recover)
        self.assertEqual(res_recover["sealed_new"], 4)

        ver_final = verify_ledger_and_files(
            ledger_path=db_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir,),
            check_files=True,
        )
        self.assertTrue(ver_final["passed"], ver_final)
        self.assertEqual(ver_final["verified_count"], 6)

    def test_concurrent_sealing_serializes_without_duplicates_or_chain_corruption(
        self,
    ) -> None:
        conc_rfdb = self.root / "rf_conc.db"
        conc_ring = self.root / "ring_conc"
        _create_rfdb_with_segments(conc_rfdb, conc_ring, count=10)
        # Pre-anchor key once so threads race directly on SQLite WAL sealing
        anchor_or_load_signing_key(
            key_path=self.out_dir / "vault_key.json",
            hwrng_path=self.hwrng,
        )

        results: list[dict] = []
        errors: list[Exception] = []
        barrier = threading.Barrier(4)

        def _worker() -> None:
            try:
                barrier.wait(timeout=5.0)
                res = seal_ring_manifest(
                    out_dir=self.out_dir,
                    rfdb_path=conc_rfdb,
                    ring_dirs=(conc_ring,),
                    hwrng_path=self.hwrng,
                    max_epoch_bytes=600,
                    lock_held=True,
                )
                results.append(res)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15.0)

        self.assertEqual(errors, [], errors)
        self.assertEqual(len(results), 4)
        for r in results:
            self.assertEqual(r["state"], STATE_LIVE_VAULT_SEALED, r)
        self.assertEqual(sum(r["sealed_new"] for r in results), 10)

        ver = verify_ledger_and_files(
            ledger_path=self.out_dir / "vault_ledger.db",
            key_path=self.out_dir / "vault_key.json",
            ring_dirs=(conc_ring,),
            check_files=True,
        )
        self.assertTrue(ver["passed"], ver)
        self.assertEqual(ver["verified_count"], 10)
        self.assertEqual(ver["errors"], [])

    def test_corrupted_sqlite_database_returns_structured_database_corrupt_error(
        self,
    ) -> None:
        seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        db_path = self.out_dir / "vault_ledger.db"
        key_path = self.out_dir / "vault_key.json"

        for label in ("random_garbage", "zero_bytes", "missing_schema_table"):
            with self.subTest(case=label):
                for p in (db_path, *sqlite_sidecar_paths(db_path)):
                    if p.exists() or p.is_symlink():
                        p.unlink()
                if label == "random_garbage":
                    db_path.write_bytes(b"NOT A SQLITE DATABASE!" * 128)
                elif label == "zero_bytes":
                    db_path.write_bytes(b"")
                elif label == "missing_schema_table":
                    conn = sqlite3.connect(str(db_path))
                    try:
                        conn.execute("CREATE TABLE unrelated(x INTEGER)")
                        conn.commit()
                    finally:
                        conn.close()

                ver = verify_ledger_and_files(
                    ledger_path=db_path,
                    key_path=key_path,
                    ring_dirs=(self.ring_dir,),
                )
                self.assertFalse(ver["passed"], ver)
                self.assertIn(
                    "database_corrupt", [e["err"] for e in ver["errors"]], ver
                )

                seal_res = seal_ring_manifest(
                    out_dir=self.out_dir,
                    rfdb_path=self.rfdb,
                    ring_dirs=(self.ring_dir,),
                    hwrng_path=self.hwrng,
                )
                self.assertEqual(
                    seal_res["state"], STATE_DEGRADED_LEDGER_CORRUPT, seal_res
                )
                self.assertEqual(seal_res["error"]["err"], "database_corrupt", seal_res)

                g3 = evaluate_gate_3(self.out_dir, ring_dirs=(self.ring_dir,))
                self.assertEqual(g3["status"], "FAIL", g3)

    def test_offline_jsonl_export_cli_and_legacy_jsonl_migration_roundtrip(self) -> None:
        # 1. Seal 4 segments across multiple epochs into SQLite WAL
        db4 = self.root / "rf4.db"
        _create_rfdb_with_segments(db4, self.ring_dir, count=4)
        res1 = seal_ring_manifest(
            out_dir=self.out_dir,
            rfdb_path=db4,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
            max_epoch_bytes=600,
        )
        self.assertEqual(res1["state"], STATE_LIVE_VAULT_SEALED)
        db_path = self.out_dir / "vault_ledger.db"
        key_path = self.out_dir / "vault_key.json"

        # 2. Export via verify.py CLI (--export-jsonl --multi-epoch)
        export_dir = self.root / "exported"
        export_dir.mkdir()
        export_path = export_dir / "vault_ledger.jsonl"
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "deck.lab.vault_sentinel.verify",
                "--ledger",
                str(db_path),
                "--export-jsonl",
                str(export_path),
                "--multi-epoch",
                "--json",
            ],
            cwd=str(Path(__file__).resolve().parents[1]),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        export_meta = json.loads(proc.stdout)
        self.assertGreaterEqual(len(export_meta["output_paths"]), 2)

        # Exported multi-epoch JSONL verifies cleanly with legacy verifier
        ver_jsonl = verify_ledger_and_files(
            ledger_path=export_path,
            key_path=key_path,
            ring_dirs=(self.ring_dir,),
            check_files=True,
        )
        self.assertTrue(ver_jsonl["passed"], ver_jsonl)
        self.assertEqual(ver_jsonl["verified_count"], 4)

        # 3. Copy exported JSONL + key into a fresh legacy out_dir and run seal_ring_manifest
        # with all 6 segments -> auto-migrates legacy JSONL into SQLite WAL and seals remaining 2
        legacy_dir = self.root / "legacy_out"
        legacy_dir.mkdir()
        for fpath in export_dir.iterdir():
            shutil.copy2(fpath, legacy_dir / fpath.name)
        shutil.copy2(key_path, legacy_dir / "vault_key.json")

        res_mig = seal_ring_manifest(
            out_dir=legacy_dir,
            rfdb_path=self.rfdb,
            ring_dirs=(self.ring_dir,),
            hwrng_path=self.hwrng,
        )
        self.assertEqual(res_mig["state"], STATE_LIVE_VAULT_SEALED, res_mig)
        self.assertEqual(res_mig["sealed_new"], 2)
        self.assertTrue((legacy_dir / "vault_ledger.db").is_file())

        ver_mig = verify_ledger_and_files(
            ledger_path=legacy_dir / "vault_ledger.db",
            key_path=legacy_dir / "vault_key.json",
            ring_dirs=(self.ring_dir,),
            check_files=True,
        )
        self.assertTrue(ver_mig["passed"], ver_mig)
        self.assertEqual(ver_mig["verified_count"], 6)

    def test_protected_out_files_includes_sqlite_db_and_sidecars(self) -> None:
        for name in (
            "vault_ledger.db",
            "vault_ledger.db-wal",
            "vault_ledger.db-shm",
            "vault_ledger.db-journal",
            "vault_ledger.jsonl",
            "vault_key.json",
        ):
            self.assertIn(name, PROTECTED_OUT_FILES)

        self.out_dir.mkdir(parents=True, exist_ok=True)
        for name in (
            "vault_ledger.db",
            "vault_ledger.db-wal",
            "vault_ledger.db-shm",
            "vault_ledger.db-journal",
        ):
            (self.out_dir / name).write_bytes(b"X" * 2048)
        evictable = self.out_dir / "old_report.json"
        evictable.write_bytes(b"Y" * 4096)

        evicted = enforce_out_cap(self.out_dir, max_bytes=1024)
        self.assertIn("old_report.json", evicted)
        for name in (
            "vault_ledger.db",
            "vault_ledger.db-wal",
            "vault_ledger.db-shm",
            "vault_ledger.db-journal",
        ):
            self.assertTrue((self.out_dir / name).exists(), f"{name} was evicted!")


if __name__ == "__main__":
    unittest.main()
