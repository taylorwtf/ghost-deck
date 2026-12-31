#!/usr/bin/env python3
"""Unit tests for deck/lab/runtime.py, bounded lab storage, flock guards, and path isolation."""

from __future__ import annotations

import ast
import contextlib
import errno
import io
import json
import os
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab import (
    acoustic_probe,
    gates as lab_gates,
    gnss_probe,
    lte_phy_tap,
    modem_ctrl_probe,
    rf_room_map,
    rtl_sdr,
    runtime,
    sensor_probe,
    standalone_diag_probe,
    wifi_motion_lab,
    wifi_phy_probe,
)
from deck.lab.power_profile import io_utils as power_io_utils
from deck.lab.rtl_sdr.capture import RtlCaptureRunner
from deck.lab.sensor_probe.fusion_daemon import LabFusionDaemon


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

    def test_lock_helpers_reject_fifo_directory_and_toctou_without_blocking_or_fd_leak(
        self,
    ) -> None:
        self.assertIn("STANDBY_LOCK_INVALID_FILE", runtime.__all__)

        # 1. FIFO lockfile: is_lock_held returns False quickly; try_acquire & acquire_exclusive_lock refuse
        fifo_lock = Path(self.tmpdir) / "daemon.fifo.lock"
        os.mkfifo(fifo_lock)

        t0 = time.monotonic()
        held = runtime.is_lock_held(fifo_lock)
        elapsed = time.monotonic() - t0
        self.assertFalse(held)
        self.assertLess(elapsed, 0.1)

        lock_fifo = runtime.LabInstanceLock(fifo_lock)
        res_fifo = lock_fifo.try_acquire()
        self.assertFalse(res_fifo.acquired)
        self.assertEqual(res_fifo.status, "STANDBY")
        self.assertEqual(res_fifo.reason, runtime.STANDBY_LOCK_INVALID_FILE)
        self.assertIsNone(res_fifo.owner_pid)
        self.assertFalse(lock_fifo.locked)
        self.assertIsNone(runtime.acquire_exclusive_lock(fifo_lock))

        # 2. Directory lockfile: refused with STANDBY_LOCK_INVALID_FILE
        dir_lock = Path(self.tmpdir) / "dir.lock"
        dir_lock.mkdir()
        self.assertFalse(runtime.is_lock_held(dir_lock))
        lock_dir = runtime.LabInstanceLock(dir_lock)
        res_dir = lock_dir.try_acquire()
        self.assertFalse(res_dir.acquired)
        self.assertEqual(res_dir.status, "STANDBY")
        self.assertEqual(res_dir.reason, runtime.STANDBY_LOCK_INVALID_FILE)
        self.assertIsNone(res_dir.owner_pid)
        self.assertFalse(lock_dir.locked)
        self.assertIsNone(runtime.acquire_exclusive_lock(dir_lock))

        # 3. Symlinked parent directory remains compatible (O_NOFOLLOW applies to leaf)
        real_parent = Path(self.tmpdir) / "real_parent"
        real_parent.mkdir()
        sym_parent = Path(self.tmpdir) / "sym_parent"
        os.symlink(real_parent, sym_parent)
        nested_lock = sym_parent / "ok.lock"
        parent_lock = runtime.LabInstanceLock(nested_lock)
        res_parent = parent_lock.try_acquire()
        self.assertTrue(res_parent.acquired)
        try:
            self.assertTrue(runtime.is_lock_held(nested_lock))
        finally:
            parent_lock.release()
        self.assertFalse(runtime.is_lock_held(nested_lock))

        # 4. TOCTOU EISDIR / ENXIO from os.open maps to STANDBY_LOCK_INVALID_FILE and passes O_NONBLOCK
        observed_flags: list[int] = []
        for err_no in (errno.EISDIR, errno.ENXIO):
            race_path = Path(self.tmpdir) / f"race_{err_no}.lock"

            def _raise_open(path: str, flags: int, mode: int = 0o600, _e: int = err_no) -> int:
                observed_flags.append(flags)
                raise OSError(_e, os.strerror(_e), path)

            with mock.patch.object(runtime.os, "open", side_effect=_raise_open):
                res_race = runtime.LabInstanceLock(race_path).try_acquire()
            self.assertFalse(res_race.acquired)
            self.assertEqual(res_race.status, "STANDBY")
            self.assertEqual(res_race.reason, runtime.STANDBY_LOCK_INVALID_FILE)
            self.assertIsNone(res_race.owner_pid)

        expected_open_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        for fl in observed_flags:
            self.assertEqual(fl & expected_open_flags, expected_open_flags)

        # 5. Post-open fstat sees non-regular file -> closes FD cleanly for try_acquire & is_lock_held
        fake_fifo_st = os.stat_result((stat.S_IFIFO | 0o600, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        real_close = os.close

        for mode in ("try_acquire", "is_lock_held"):
            closed_fds: list[int] = []

            def _track_close(fd: int, _closed: list[int] = closed_fds) -> None:
                _closed.append(fd)
                real_close(fd)

            r_fd, w_fd = os.pipe()
            try:
                if mode == "try_acquire":
                    target = Path(self.tmpdir) / "fstat_race.lock"
                    with (
                        mock.patch.object(runtime.os, "open", return_value=w_fd),
                        mock.patch.object(runtime.os, "fstat", return_value=fake_fifo_st),
                        mock.patch.object(runtime.os, "close", side_effect=_track_close),
                    ):
                        lock_race = runtime.LabInstanceLock(target)
                        res_fstat = lock_race.try_acquire()
                    self.assertFalse(res_fstat.acquired)
                    self.assertEqual(res_fstat.reason, runtime.STANDBY_LOCK_INVALID_FILE)
                    self.assertFalse(lock_race.locked)
                    self.assertIn(w_fd, closed_fds)
                else:
                    target = Path(self.tmpdir) / "fstat_held_race.lock"
                    target.write_text("", encoding="utf-8")
                    with (
                        mock.patch.object(runtime.os, "open", return_value=w_fd),
                        mock.patch.object(runtime.os, "fstat", return_value=fake_fifo_st),
                        mock.patch.object(runtime.os, "close", side_effect=_track_close),
                    ):
                        self.assertFalse(runtime.is_lock_held(target))
                    self.assertIn(w_fd, closed_fds)
            finally:
                os.close(r_fd)
                if w_fd not in closed_fds:
                    os.close(w_fd)

    def test_lock_try_acquire_releases_and_closes_on_pid_write_oserror(self) -> None:
        real_open = os.open
        real_close = os.close

        for hook in ("ftruncate", "write", "fsync"):
            with self.subTest(hook=hook):
                lock_path = Path(self.tmpdir) / f"pid_fail_{hook}.lock"
                opened_fds: list[int] = []
                closed_fds: list[int] = []

                def _spy_open(path: str, flags: int, mode: int = 0o777, *args, **kwargs) -> int:
                    fd = real_open(path, flags, mode, *args, **kwargs)
                    opened_fds.append(fd)
                    return fd

                def _spy_close(fd: int) -> None:
                    closed_fds.append(fd)
                    real_close(fd)

                with (
                    mock.patch.object(runtime.os, "open", side_effect=_spy_open),
                    mock.patch.object(runtime.os, "close", side_effect=_spy_close),
                    mock.patch.object(
                        runtime.os,
                        hook,
                        side_effect=OSError(errno.ENOSPC, "No space left on device"),
                    ),
                ):
                    lock = runtime.LabInstanceLock(lock_path)
                    res = lock.try_acquire()

                self.assertFalse(res.acquired)
                self.assertEqual(res.status, "STANDBY")
                self.assertEqual(
                    res.reason, f"{runtime.STANDBY_LOCK_IO_ERROR_PREFIX}{errno.ENOSPC}"
                )
                self.assertIsNone(res.owner_pid)
                self.assertFalse(lock.locked)
                self.assertEqual(len(opened_fds), 1)
                self.assertEqual(closed_fds, opened_fds)
                # Lock must be unlocked so another handle can acquire immediately
                self.assertFalse(runtime.is_lock_held(lock_path))
                followup = runtime.LabInstanceLock(lock_path)
                res_ok = followup.try_acquire()
                self.assertTrue(res_ok.acquired)
                followup.release()

    def test_load_json_opt_and_load_jsonl_reject_symlinks_non_regular_and_oversized(
        self,
    ) -> None:
        self.assertIn("DEFAULT_MAX_JSON_READ_BYTES", runtime.__all__)
        self.assertIn("DEFAULT_MAX_JSONL_READ_BYTES", runtime.__all__)

        # 1. Symlinked JSON & JSONL targets (valid and broken) are refused
        real_json = Path(self.tmpdir) / "real.json"
        real_json.write_text('{"secret": true}\n', encoding="utf-8")
        sym_json = Path(self.tmpdir) / "sym.json"
        os.symlink(real_json, sym_json)
        broken_json = Path(self.tmpdir) / "broken.json"
        os.symlink(Path(self.tmpdir) / "missing.json", broken_json)

        self.assertEqual(runtime.load_json_opt(real_json), {"secret": True})
        self.assertIsNone(runtime.load_json_opt(sym_json))
        self.assertIsNone(runtime.load_json_opt(broken_json))

        real_jsonl = Path(self.tmpdir) / "real.jsonl"
        real_jsonl.write_text('{"seq": 1}\n{"seq": 2}\n', encoding="utf-8")
        sym_jsonl = Path(self.tmpdir) / "sym.jsonl"
        os.symlink(real_jsonl, sym_jsonl)
        broken_jsonl = Path(self.tmpdir) / "broken.jsonl"
        os.symlink(Path(self.tmpdir) / "missing.jsonl", broken_jsonl)

        self.assertEqual(runtime.load_jsonl(real_jsonl), [{"seq": 1}, {"seq": 2}])
        self.assertEqual(runtime.load_jsonl(sym_jsonl), [])
        self.assertEqual(runtime.load_jsonl(broken_jsonl), [])

        # 2. FIFO and directory targets are refused immediately without blocking
        fifo_path = Path(self.tmpdir) / "reader.fifo"
        os.mkfifo(fifo_path)
        t0 = time.monotonic()
        self.assertIsNone(runtime.load_json_opt(fifo_path))
        self.assertEqual(runtime.load_jsonl(fifo_path), [])
        self.assertLess(time.monotonic() - t0, 0.1)

        dir_path = Path(self.tmpdir) / "reader_dir"
        dir_path.mkdir()
        self.assertIsNone(runtime.load_json_opt(dir_path))
        self.assertEqual(runtime.load_jsonl(dir_path), [])

        # 3. Byte-cap enforcement (exact boundary passes, +1 byte refused)
        json_bytes = b'{"k":"1234"}'
        bounded_json = Path(self.tmpdir) / "bounded.json"
        bounded_json.write_bytes(json_bytes)
        self.assertEqual(
            runtime.load_json_opt(bounded_json, max_bytes=len(json_bytes)),
            {"k": "1234"},
        )
        self.assertIsNone(
            runtime.load_json_opt(bounded_json, max_bytes=len(json_bytes) - 1)
        )

        jsonl_bytes = b'{"n":1}\n{"n":2}\n'
        bounded_jsonl = Path(self.tmpdir) / "bounded.jsonl"
        bounded_jsonl.write_bytes(jsonl_bytes)
        self.assertEqual(
            runtime.load_jsonl(bounded_jsonl, max_bytes=len(jsonl_bytes)),
            [{"n": 1}, {"n": 2}],
        )
        self.assertEqual(
            runtime.load_jsonl(bounded_jsonl, max_bytes=len(jsonl_bytes) - 1),
            [],
        )

        # 4. Bounded read enforces max_bytes even if fstat reports smaller st_size
        growing_json = Path(self.tmpdir) / "growing.json"
        growing_json.write_text('{"payload": "' + ("x" * 128) + '"}\n', encoding="utf-8")
        small_reg_st = os.stat_result((stat.S_IFREG | 0o600, 0, 0, 1, 0, 0, 4, 0, 0, 0))
        real_close = os.close
        closed_fds: list[int] = []

        def _spy_close(fd: int) -> None:
            closed_fds.append(fd)
            real_close(fd)

        with (
            mock.patch.object(runtime.os, "fstat", return_value=small_reg_st),
            mock.patch.object(runtime.os, "close", side_effect=_spy_close),
        ):
            self.assertIsNone(runtime.load_json_opt(growing_json, max_bytes=32))
            self.assertEqual(runtime.load_jsonl(growing_json, max_bytes=32), [])
        self.assertEqual(len(closed_fds), 2)

        # 5. Symlinked parent directory remains compatible
        real_dir = Path(self.tmpdir) / "real_reader_dir"
        real_dir.mkdir()
        (real_dir / "state.json").write_text('{"ok": 1}\n', encoding="utf-8")
        (real_dir / "events.jsonl").write_text('{"ev": 1}\n', encoding="utf-8")
        sym_dir = Path(self.tmpdir) / "sym_reader_dir"
        os.symlink(real_dir, sym_dir)
        self.assertEqual(runtime.load_json_opt(sym_dir / "state.json"), {"ok": 1})
        self.assertEqual(runtime.load_jsonl(sym_dir / "events.jsonl"), [{"ev": 1}])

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

    def test_append_regular_bytes_and_rotating_writer_reject_symlinks_and_non_regular(
        self,
    ) -> None:
        # Regular append with optional fsync works as expected
        regular = os.path.join(self.tmpdir, "nested", "regular.jsonl")
        with mock.patch.object(runtime.os, "fsync", wraps=os.fsync) as mock_fsync:
            n1 = runtime.append_regular_bytes(regular, b'{"a":1}\n', fsync=False)
            self.assertEqual(n1, 8)
            self.assertEqual(mock_fsync.call_count, 0)
            n2 = runtime.append_regular_bytes(regular, b'{"a":2}\n', fsync=True)
            self.assertEqual(n2, 8)
            self.assertEqual(mock_fsync.call_count, 1)
        self.assertEqual(
            Path(regular).read_bytes(),
            b'{"a":1}\n{"a":2}\n',
        )

        # Symlink target is rejected with ELOOP and target remains unmodified
        victim = Path(self.tmpdir) / "victim.txt"
        victim.write_text("KEEP\n", encoding="utf-8")
        sym_path = Path(self.tmpdir) / "stream_link.jsonl"
        os.symlink(victim, sym_path)

        with self.assertRaises(OSError) as ctx_helper:
            runtime.append_regular_bytes(sym_path, b"injected\n")
        self.assertEqual(ctx_helper.exception.errno, errno.ELOOP)
        self.assertEqual(victim.read_text(encoding="utf-8"), "KEEP\n")

        writer = runtime.RotatingJsonlWriter(
            sym_path, max_file_bytes=256, backup_count=2
        )
        with self.assertRaises(OSError) as ctx_writer:
            writer.append({"seq": 1, "msg": "must_not_follow"})
        self.assertEqual(ctx_writer.exception.errno, errno.ELOOP)
        self.assertEqual(victim.read_text(encoding="utf-8"), "KEEP\n")
        self.assertEqual(writer.total_bytes(), 0)
        self.assertFalse(os.path.lexists(f"{sym_path}.1"))

        # Dangling symlink is also rejected with ELOOP without creating target
        dangling_target = Path(self.tmpdir) / "does_not_exist.txt"
        dangling_link = Path(self.tmpdir) / "dangling.jsonl"
        os.symlink(dangling_target, dangling_link)
        with self.assertRaises(OSError) as ctx_dangling:
            runtime.RotatingJsonlWriter(dangling_link, max_file_bytes=256).append(
                {"seq": 1}
            )
        self.assertEqual(ctx_dangling.exception.errno, errno.ELOOP)
        self.assertFalse(dangling_target.exists())

        # Directory target is rejected with EINVAL
        dir_target = Path(self.tmpdir) / "as_dir.jsonl"
        dir_target.mkdir()
        with self.assertRaises(OSError) as ctx_dir_helper:
            runtime.append_regular_bytes(dir_target, b"x\n")
        self.assertEqual(ctx_dir_helper.exception.errno, errno.EINVAL)
        with self.assertRaises(OSError) as ctx_dir_writer:
            runtime.RotatingJsonlWriter(dir_target, max_file_bytes=256).append(
                {"seq": 1}
            )
        self.assertEqual(ctx_dir_writer.exception.errno, errno.EINVAL)

        # FIFO (named pipe) target is rejected with EINVAL without blocking
        fifo_target = Path(self.tmpdir) / "as_fifo.jsonl"
        os.mkfifo(fifo_target)
        with self.assertRaises(OSError) as ctx_fifo_helper:
            runtime.append_regular_bytes(fifo_target, b"x\n")
        self.assertEqual(ctx_fifo_helper.exception.errno, errno.EINVAL)
        with self.assertRaises(OSError) as ctx_fifo_writer:
            runtime.RotatingJsonlWriter(fifo_target, max_file_bytes=256).append(
                {"seq": 1}
            )
        self.assertEqual(ctx_fifo_writer.exception.errno, errno.EINVAL)

        # Raw FD is closed cleanly when post-open fstat sees a non-regular file
        closed_fds: list[int] = []
        fake_st = os.stat_result((stat.S_IFIFO | 0o600, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        real_close = os.close

        def _track_close(fd: int) -> None:
            closed_fds.append(fd)
            real_close(fd)

        r_fd, w_fd = os.pipe()
        try:
            with (
                mock.patch.object(runtime.os, "open", return_value=w_fd),
                mock.patch.object(runtime.os, "fstat", return_value=fake_st),
                mock.patch.object(runtime.os, "close", side_effect=_track_close),
            ):
                with self.assertRaises(OSError) as ctx_fstat:
                    runtime.append_regular_bytes(
                        os.path.join(self.tmpdir, "race_target.jsonl"),
                        b"x\n",
                    )
                self.assertEqual(ctx_fstat.exception.errno, errno.EINVAL)
                self.assertIn(w_fd, closed_fds)
        finally:
            os.close(r_fd)
            if w_fd not in closed_fds:
                os.close(w_fd)

    def test_rotating_jsonl_writer_try_append_non_fatal_and_strict_append_contract(
        self,
    ) -> None:
        # 1. Regular file -> ok=True with bytes_written and structured to_dict()
        regular = Path(self.tmpdir) / "try_regular.jsonl"
        reg_writer = runtime.RotatingJsonlWriter(
            regular, max_file_bytes=512, backup_count=2
        )
        ok_res = reg_writer.try_append({"seq": 1, "event": "ok"})
        self.assertIsInstance(ok_res, runtime.JsonlAppendResult)
        self.assertTrue(ok_res.ok)
        self.assertGreater(ok_res.bytes_written, 0)
        self.assertEqual(ok_res.reason, runtime.EVENT_LOG_OK)
        self.assertIsNone(ok_res.errno)
        self.assertEqual(ok_res.path, str(regular))
        self.assertEqual(
            ok_res.to_dict(),
            {
                "ok": True,
                "bytes_written": ok_res.bytes_written,
                "reason": runtime.EVENT_LOG_OK,
                "errno": None,
                "path": str(regular),
            },
        )
        self.assertEqual(
            json.loads(regular.read_text(encoding="utf-8").strip()),
            {"seq": 1, "event": "ok"},
        )

        # 2. Symlink target -> ok=False with ELOOP, victim untouched, strict append raises
        victim = Path(self.tmpdir) / "try_victim.txt"
        victim.write_text("KEEP\n", encoding="utf-8")
        sym_path = Path(self.tmpdir) / "try_sym.jsonl"
        os.symlink(victim, sym_path)
        sym_writer = runtime.RotatingJsonlWriter(
            sym_path, max_file_bytes=512, backup_count=2
        )
        sym_res = sym_writer.try_append({"seq": 2})
        self.assertFalse(sym_res.ok)
        self.assertEqual(sym_res.bytes_written, 0)
        self.assertEqual(sym_res.reason, runtime.EVENT_LOG_UNSAFE_SYMLINK)
        self.assertEqual(sym_res.errno, errno.ELOOP)
        self.assertEqual(sym_res.path, str(sym_path))
        self.assertEqual(victim.read_text(encoding="utf-8"), "KEEP\n")
        self.assertFalse(os.path.lexists(f"{sym_path}.1"))
        with self.assertRaises(OSError) as ctx_sym:
            sym_writer.append({"seq": 2})
        self.assertEqual(ctx_sym.exception.errno, errno.ELOOP)

        # 3. Dangling symlink -> ok=False with ELOOP, target not created
        dangling_target = Path(self.tmpdir) / "try_dangling_target.txt"
        dangling_link = Path(self.tmpdir) / "try_dangling.jsonl"
        os.symlink(dangling_target, dangling_link)
        dangling_writer = runtime.RotatingJsonlWriter(dangling_link, max_file_bytes=512)
        dangling_res = dangling_writer.try_append({"seq": 3})
        self.assertFalse(dangling_res.ok)
        self.assertEqual(dangling_res.reason, runtime.EVENT_LOG_UNSAFE_SYMLINK)
        self.assertEqual(dangling_res.errno, errno.ELOOP)
        self.assertFalse(dangling_target.exists())
        with self.assertRaises(OSError) as ctx_dangling:
            dangling_writer.append({"seq": 3})
        self.assertEqual(ctx_dangling.exception.errno, errno.ELOOP)

        # 4. Directory target -> ok=False with EINVAL, strict append raises
        dir_target = Path(self.tmpdir) / "try_dir.jsonl"
        dir_target.mkdir()
        dir_writer = runtime.RotatingJsonlWriter(dir_target, max_file_bytes=512)
        dir_res = dir_writer.try_append({"seq": 4})
        self.assertFalse(dir_res.ok)
        self.assertEqual(dir_res.bytes_written, 0)
        self.assertEqual(dir_res.reason, runtime.EVENT_LOG_NON_REGULAR)
        self.assertEqual(dir_res.errno, errno.EINVAL)
        with self.assertRaises(OSError) as ctx_dir:
            dir_writer.append({"seq": 4})
        self.assertEqual(ctx_dir.exception.errno, errno.EINVAL)

        # 5. FIFO target -> ok=False with EINVAL without blocking, strict append raises
        fifo_target = Path(self.tmpdir) / "try_fifo.jsonl"
        os.mkfifo(fifo_target)
        fifo_writer = runtime.RotatingJsonlWriter(fifo_target, max_file_bytes=512)
        fifo_res = fifo_writer.try_append({"seq": 5})
        self.assertFalse(fifo_res.ok)
        self.assertEqual(fifo_res.bytes_written, 0)
        self.assertEqual(fifo_res.reason, runtime.EVENT_LOG_NON_REGULAR)
        self.assertEqual(fifo_res.errno, errno.EINVAL)
        with self.assertRaises(OSError) as ctx_fifo:
            fifo_writer.append({"seq": 5})
        self.assertEqual(ctx_fifo.exception.errno, errno.EINVAL)

        # 6. Simulated ENOSPC -> ok=False with numeric errno reason, strict append raises
        enospc_err = OSError(errno.ENOSPC, "No space left on device")
        with mock.patch.object(
            runtime, "append_regular_bytes", side_effect=enospc_err
        ):
            enospc_res = reg_writer.try_append({"seq": 6})
            self.assertFalse(enospc_res.ok)
            self.assertEqual(enospc_res.bytes_written, 0)
            self.assertEqual(
                enospc_res.reason,
                f"{runtime.EVENT_LOG_IO_ERROR_PREFIX}{errno.ENOSPC}",
            )
            self.assertEqual(enospc_res.errno, errno.ENOSPC)
            self.assertEqual(enospc_res.path, str(regular))
            with self.assertRaises(OSError) as ctx_enospc:
                reg_writer.append({"seq": 6})
            self.assertEqual(ctx_enospc.exception.errno, errno.ENOSPC)

    def test_rotating_jsonl_writer_rejects_mismatched_caps_and_oversized_records(
        self,
    ) -> None:
        # 1. max_file_bytes > max_total_bytes raises ValueError
        mismatch_path = Path(self.tmpdir) / "mismatch.jsonl"
        with self.assertRaises(ValueError):
            runtime.RotatingJsonlWriter(
                mismatch_path,
                max_file_bytes=2048,
                max_total_bytes=512,
            )

        # Equal caps are accepted and strictly enforced
        equal_path = Path(self.tmpdir) / "equal_caps.jsonl"
        equal_writer = runtime.RotatingJsonlWriter(
            equal_path,
            max_file_bytes=512,
            max_total_bytes=512,
            backup_count=2,
        )
        for i in range(10):
            equal_writer.append({"seq": i, "pad": "a" * 200})
            self.assertLessEqual(equal_writer.total_bytes(), 512)

        # 2. Oversized 711-byte record against max_total_bytes=512
        oversized_path = Path(self.tmpdir) / "oversized.jsonl"
        oversized_writer = runtime.RotatingJsonlWriter(
            oversized_path,
            max_total_bytes=512,
            backup_count=2,
        )
        # Construct an exact 711-byte serialized JSONL record:
        # '{"payload":"' (12) + 696*'x' + '"}\n' (3) == 711 bytes
        big_record = {"payload": "x" * 696}
        serialized_len = len(
            (
                json.dumps(
                    big_record,
                    separators=(",", ":"),
                    sort_keys=True,
                    allow_nan=False,
                )
                + "\n"
            ).encode("utf-8")
        )
        self.assertEqual(serialized_len, 711)

        with self.assertRaises(ValueError):
            oversized_writer.append(big_record)
        self.assertEqual(oversized_writer.total_bytes(), 0)
        self.assertFalse(oversized_path.exists())

        res = oversized_writer.try_append(big_record)
        self.assertEqual(
            res,
            runtime.JsonlAppendResult(
                ok=False,
                bytes_written=0,
                reason=runtime.EVENT_LOG_RECORD_TOO_LARGE,
                errno=None,
                path=str(oversized_path),
            ),
        )
        self.assertEqual(oversized_writer.total_bytes(), 0)
        self.assertFalse(oversized_path.exists())

        # 3. Record exceeding segment_cap (256) but <= max_total_bytes (512) is rejected
        # without rotating or disturbing existing records
        ok_res = oversized_writer.try_append({"seq": 1, "msg": "small"})
        self.assertTrue(ok_res.ok)
        before_bytes = oversized_writer.total_bytes()
        seg_exceeding = {"payload": "y" * 300}
        with self.assertRaises(ValueError):
            oversized_writer.append(seg_exceeding)
        seg_res = oversized_writer.try_append(seg_exceeding)
        self.assertFalse(seg_res.ok)
        self.assertEqual(seg_res.bytes_written, 0)
        self.assertEqual(seg_res.reason, runtime.EVENT_LOG_RECORD_TOO_LARGE)
        self.assertIsNone(seg_res.errno)
        self.assertEqual(oversized_writer.total_bytes(), before_bytes)
        self.assertFalse(os.path.lexists(f"{oversized_path}.1"))

        # 4. Strict max_total_bytes enforcement across active + backups on every call
        strict_path = Path(self.tmpdir) / "strict_total.jsonl"
        strict_writer = runtime.RotatingJsonlWriter(
            strict_path,
            max_total_bytes=512,
            backup_count=2,
        )
        for i in range(25):
            r = strict_writer.try_append({"seq": i, "pad": "z" * 160})
            self.assertTrue(r.ok)
            self.assertLessEqual(strict_writer.total_bytes(), 512)

    def test_rotating_jsonl_writer_rotation_refuses_backup_dirs_fifos_and_symlinks(
        self,
    ) -> None:
        # 1. Directory at .1 -> EINVAL in append, EVENT_LOG_NON_REGULAR in try_append
        dir_log = Path(self.tmpdir) / "rot_dir.jsonl"
        dir_writer = runtime.RotatingJsonlWriter(
            dir_log, max_file_bytes=256, backup_count=2
        )
        dir_writer.append({"seq": 1, "pad": "a" * 180})
        backup1_dir = Path(f"{dir_log}.1")
        backup1_dir.mkdir()
        marker = backup1_dir / "keep.txt"
        marker.write_text("DO_NOT_TOUCH\n", encoding="utf-8")

        with self.assertRaises(OSError) as ctx_dir:
            dir_writer.append({"seq": 2, "pad": "b" * 180})
        self.assertEqual(ctx_dir.exception.errno, errno.EINVAL)
        self.assertTrue(backup1_dir.is_dir())
        self.assertEqual(marker.read_text(encoding="utf-8"), "DO_NOT_TOUCH\n")

        res_dir = dir_writer.try_append({"seq": 2, "pad": "b" * 180})
        self.assertFalse(res_dir.ok)
        self.assertEqual(res_dir.bytes_written, 0)
        self.assertEqual(res_dir.reason, runtime.EVENT_LOG_NON_REGULAR)
        self.assertEqual(res_dir.errno, errno.EINVAL)
        self.assertTrue(backup1_dir.is_dir())
        self.assertEqual(marker.read_text(encoding="utf-8"), "DO_NOT_TOUCH\n")

        # 2. FIFO at .1 -> EINVAL in append, EVENT_LOG_NON_REGULAR in try_append
        fifo_log = Path(self.tmpdir) / "rot_fifo.jsonl"
        fifo_writer = runtime.RotatingJsonlWriter(
            fifo_log, max_file_bytes=256, backup_count=2
        )
        fifo_writer.append({"seq": 1, "pad": "a" * 180})
        backup1_fifo = Path(f"{fifo_log}.1")
        os.mkfifo(backup1_fifo)

        with self.assertRaises(OSError) as ctx_fifo:
            fifo_writer.append({"seq": 2, "pad": "b" * 180})
        self.assertEqual(ctx_fifo.exception.errno, errno.EINVAL)
        self.assertTrue(stat.S_ISFIFO(os.lstat(backup1_fifo).st_mode))

        res_fifo = fifo_writer.try_append({"seq": 2, "pad": "b" * 180})
        self.assertFalse(res_fifo.ok)
        self.assertEqual(res_fifo.reason, runtime.EVENT_LOG_NON_REGULAR)
        self.assertEqual(res_fifo.errno, errno.EINVAL)
        self.assertTrue(stat.S_ISFIFO(os.lstat(backup1_fifo).st_mode))

        # 3. Symlink at .1 -> ELOOP in append, EVENT_LOG_UNSAFE_SYMLINK in try_append,
        # symlink and victim target untouched
        sym_log = Path(self.tmpdir) / "rot_sym.jsonl"
        sym_writer = runtime.RotatingJsonlWriter(
            sym_log, max_file_bytes=256, backup_count=2
        )
        sym_writer.append({"seq": 1, "pad": "a" * 180})
        victim = Path(self.tmpdir) / "rot_victim.txt"
        victim.write_text("KEEP_VICTIM\n", encoding="utf-8")
        backup1_sym = Path(f"{sym_log}.1")
        os.symlink(victim, backup1_sym)

        with self.assertRaises(OSError) as ctx_sym:
            sym_writer.append({"seq": 2, "pad": "b" * 180})
        self.assertEqual(ctx_sym.exception.errno, errno.ELOOP)
        self.assertTrue(backup1_sym.is_symlink())
        self.assertEqual(os.readlink(backup1_sym), str(victim))
        self.assertEqual(victim.read_text(encoding="utf-8"), "KEEP_VICTIM\n")

        res_sym = sym_writer.try_append({"seq": 2, "pad": "b" * 180})
        self.assertFalse(res_sym.ok)
        self.assertEqual(res_sym.bytes_written, 0)
        self.assertEqual(res_sym.reason, runtime.EVENT_LOG_UNSAFE_SYMLINK)
        self.assertEqual(res_sym.errno, errno.ELOOP)
        self.assertTrue(backup1_sym.is_symlink())
        self.assertEqual(os.readlink(backup1_sym), str(victim))
        self.assertEqual(victim.read_text(encoding="utf-8"), "KEEP_VICTIM\n")

        # 4. Symlink at .2 when .1 is regular -> ELOOP, .2 and .1 untouched
        sym2_log = Path(self.tmpdir) / "rot_sym2.jsonl"
        sym2_writer = runtime.RotatingJsonlWriter(
            sym2_log, max_file_bytes=256, backup_count=2
        )
        sym2_writer.append({"seq": 1, "pad": "a" * 180})
        sym2_writer.append({"seq": 2, "pad": "b" * 180})
        self.assertTrue(Path(f"{sym2_log}.1").is_file())
        backup1_before = Path(f"{sym2_log}.1").read_bytes()
        victim2 = Path(self.tmpdir) / "rot_victim2.txt"
        victim2.write_text("KEEP_VICTIM_2\n", encoding="utf-8")
        backup2_sym = Path(f"{sym2_log}.2")
        os.symlink(victim2, backup2_sym)

        with self.assertRaises(OSError) as ctx_sym2:
            sym2_writer.append({"seq": 3, "pad": "c" * 180})
        self.assertEqual(ctx_sym2.exception.errno, errno.ELOOP)
        self.assertTrue(backup2_sym.is_symlink())
        self.assertEqual(victim2.read_text(encoding="utf-8"), "KEEP_VICTIM_2\n")
        self.assertEqual(Path(f"{sym2_log}.1").read_bytes(), backup1_before)

        res_sym2 = sym2_writer.try_append({"seq": 3, "pad": "c" * 180})
        self.assertFalse(res_sym2.ok)
        self.assertEqual(res_sym2.reason, runtime.EVENT_LOG_UNSAFE_SYMLINK)
        self.assertEqual(res_sym2.errno, errno.ELOOP)
        self.assertTrue(backup2_sym.is_symlink())
        self.assertEqual(victim2.read_text(encoding="utf-8"), "KEEP_VICTIM_2\n")

    def test_rotating_jsonl_writer_try_append_handles_serialization_errors(
        self,
    ) -> None:
        log_path = Path(self.tmpdir) / "ser_err.jsonl"
        writer = runtime.RotatingJsonlWriter(
            log_path, max_file_bytes=512, backup_count=2
        )

        # Non-finite floats: NaN, +Inf, -Inf
        for bad_float in (float("nan"), float("inf"), float("-inf")):
            record = {"val": bad_float}
            res = writer.try_append(record)
            self.assertEqual(
                res,
                runtime.JsonlAppendResult(
                    ok=False,
                    bytes_written=0,
                    reason=runtime.EVENT_LOG_SERIALIZATION_ERROR,
                    errno=None,
                    path=str(log_path),
                ),
            )
            with self.assertRaises(ValueError):
                writer.append(record)

        # Non-JSON-serializable object
        bad_obj_record = {"bad": {1, 2, 3}}
        res_obj = writer.try_append(bad_obj_record)
        self.assertEqual(
            res_obj,
            runtime.JsonlAppendResult(
                ok=False,
                bytes_written=0,
                reason=runtime.EVENT_LOG_SERIALIZATION_ERROR,
                errno=None,
                path=str(log_path),
            ),
        )
        with self.assertRaises(TypeError):
            writer.append(bad_obj_record)

        self.assertEqual(writer.total_bytes(), 0)
        self.assertFalse(log_path.exists())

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

    def test_sqlite_pruner_per_table_retention_and_skip_missing(self) -> None:
        db_path = os.path.join(self.tmpdir, "per_table.db")
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE short_t (ts REAL)")
        conn.execute("CREATE TABLE long_t (last REAL)")
        now = 1_750_000_000.0
        conn.executemany("INSERT INTO short_t VALUES(?)", [(now - 2000,), (now - 100,)])
        conn.executemany("INSERT INTO long_t VALUES(?)", [(now - 20000,), (now - 5000,)])
        conn.commit()

        res = runtime.prune_sqlite_tables(
            conn,
            [
                ("short_t", "ts", 1000.0),
                ("long_t", "last", 10000.0),
                ("missing_t", "ts", 1000.0),
            ],
            now=now,
            max_db_bytes=10 * 1024 * 1024,
            db_path=db_path,
            skip_missing_tables=True,
        )
        self.assertFalse(res["skipped"])
        self.assertEqual(res["per_table"]["short_t"], 1)
        self.assertEqual(res["per_table"]["long_t"], 1)
        self.assertEqual(res["per_table"]["missing_t"], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM short_t").fetchone()[0], 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM long_t").fetchone()[0], 1)
        conn.close()

    def test_sqlite_pruner_multi_batch_size_cap_vacuums_at_most_once(self) -> None:
        db_path = os.path.join(self.tmpdir, "multi_batch_vacuum.db")
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE events (ts REAL, payload TEXT)")
        now = 1_750_000_000.0
        conn.executemany(
            "INSERT INTO events VALUES(?, ?)",
            [(now - 300.0 + i, "Z" * 2048) for i in range(250)],
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        ceiling = 131072
        self.assertGreater(runtime.sqlite_db_bytes(db_path), ceiling * 3)

        traced_sql: list[str] = []
        conn.set_trace_callback(traced_sql.append)
        try:
            res = runtime.prune_sqlite_tables(
                conn,
                ["events"],
                now=now,
                retention_s=86400.0,
                max_db_bytes=ceiling,
                db_path=db_path,
                batch_size=25,
                max_batches=20,
            )
        finally:
            conn.set_trace_callback(None)

        vacuum_calls = [s for s in traced_sql if s.strip().upper().startswith("VACUUM")]
        self.assertGreater(res["size_pruned"], 25)
        self.assertEqual(len(vacuum_calls), 1)
        self.assertLessEqual(runtime.sqlite_db_bytes(db_path), ceiling)
        self.assertLessEqual(res["db_bytes"], ceiling)
        conn.close()

    def test_sqlite_pruner_retention_freelist_vacuums_once_without_extra_deletes(
        self,
    ) -> None:
        db_path = os.path.join(self.tmpdir, "retention_freelist.db")
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE events (ts REAL, payload TEXT)")
        now = 1_750_000_000.0
        expired = [(now - 9000.0 + i, "X" * 2048) for i in range(150)]
        recent = [(now - 10.0 + i, "Y" * 2048) for i in range(10)]
        conn.executemany("INSERT INTO events VALUES(?, ?)", expired + recent)
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        ceiling = 131072
        self.assertGreater(runtime.sqlite_db_bytes(db_path), ceiling * 2)

        traced_sql: list[str] = []
        conn.set_trace_callback(traced_sql.append)
        try:
            res = runtime.prune_sqlite_tables(
                conn,
                ["events"],
                now=now,
                retention_s=3600.0,
                max_db_bytes=ceiling,
                db_path=db_path,
                batch_size=50,
                max_batches=10,
            )
        finally:
            conn.set_trace_callback(None)

        vacuum_calls = [s for s in traced_sql if s.strip().upper().startswith("VACUUM")]
        self.assertEqual(res["deleted"], 150)
        self.assertEqual(res["size_pruned"], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 10)
        self.assertEqual(len(vacuum_calls), 1)
        self.assertLessEqual(runtime.sqlite_db_bytes(db_path), ceiling)
        conn.close()

    def test_sqlite_live_bytes_falls_back_on_pragma_error(self) -> None:
        db_path = os.path.join(self.tmpdir, "fallback.db")
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE events (ts REAL, payload TEXT)")
        conn.execute("INSERT INTO events VALUES(1.0, ?)", ("A" * 4096,))
        conn.commit()
        conn.close()

        expected = runtime.sqlite_db_bytes(db_path)

        class _ErrorConn:
            def execute(self, _sql: str) -> None:
                raise sqlite3.OperationalError("database is locked")

        class _EmptyCursor:
            def fetchone(self) -> None:
                return None

        class _EmptyConn:
            def execute(self, _sql: str) -> _EmptyCursor:
                return _EmptyCursor()

        self.assertEqual(runtime._sqlite_live_bytes(_ErrorConn(), db_path), expected)
        self.assertEqual(runtime._sqlite_live_bytes(_EmptyConn(), db_path), expected)

    def test_sqlite_pruner_tiered_eviction_and_per_batch_recheck(self) -> None:
        db_path = os.path.join(self.tmpdir, "tiered.db")
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE telemetry_a (ts REAL, payload TEXT)")
        conn.execute("CREATE TABLE telemetry_b (ts REAL, payload TEXT)")
        conn.execute("CREATE TABLE inventory (last REAL, payload TEXT)")
        now = 1_750_000_000.0
        conn.executemany(
            "INSERT INTO telemetry_a VALUES(?, ?)",
            [(now - 500.0 + i, "A" * 2048) for i in range(180)],
        )
        conn.executemany(
            "INSERT INTO telemetry_b VALUES(?, ?)",
            [(now - 500.0 + i, "B" * 2048) for i in range(10)],
        )
        conn.executemany(
            "INSERT INTO inventory VALUES(?, ?)",
            [(now - 60.0 + i, "I" * 128) for i in range(25)],
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        ceiling = 131072
        self.assertGreater(runtime.sqlite_db_bytes(db_path), ceiling * 2)

        res = runtime.prune_sqlite_tables(
            conn,
            [
                ("telemetry_a", "ts", 86400.0),
                ("telemetry_b", "ts", 86400.0),
                ("inventory", "last", 30 * 86400.0),
            ],
            now=now,
            max_db_bytes=ceiling,
            db_path=db_path,
            batch_size=200,
            max_batches=10,
            table_tiers={"telemetry_a": 0, "telemetry_b": 0, "inventory": 1},
        )
        self.assertFalse(res["skipped"])
        self.assertGreater(res["per_table"]["telemetry_a"], 0)
        # Re-evaluating live bytes after telemetry_a stops before touching telemetry_b or inventory
        self.assertEqual(res["per_table"]["telemetry_b"], 0)
        self.assertEqual(res["per_table"]["inventory"], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM telemetry_b").fetchone()[0], 10)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM inventory").fetchone()[0], 25)
        self.assertLessEqual(runtime.sqlite_db_bytes(db_path), ceiling)
        conn.close()

    def test_sqlite_pruner_recency_floor_protects_recent_rows(self) -> None:
        db_path = os.path.join(self.tmpdir, "recency_floor.db")
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE inventory (last REAL, payload TEXT)")
        now = 1_750_000_000.0
        floor_s = 3600.0
        stale = [(now - floor_s - 100.0 - i, "S" * 2048) for i in range(160)]
        recent = [(now - floor_s, "BOUNDARY")] + [
            (now - 60.0 + i, "R" * 128) for i in range(9)
        ]
        conn.executemany("INSERT INTO inventory VALUES(?, ?)", stale + recent)
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        ceiling = 131072
        self.assertGreater(runtime.sqlite_db_bytes(db_path), ceiling * 2)

        res = runtime.prune_sqlite_tables(
            conn,
            [("inventory", "last", 30 * 86400.0)],
            now=now,
            max_db_bytes=ceiling,
            db_path=db_path,
            batch_size=40,
            max_batches=20,
            table_min_recency_s={"inventory": floor_s},
        )
        self.assertGreater(res["size_pruned"], 0)
        self.assertLessEqual(runtime.sqlite_db_bytes(db_path), ceiling)
        recent_remaining = conn.execute(
            "SELECT COUNT(*) FROM inventory WHERE last >= ?", (now - floor_s,)
        ).fetchone()[0]
        self.assertEqual(recent_remaining, 10)
        conn.close()

    def test_sqlite_pruner_prefers_incremental_vacuum_and_upgrades_legacy_db(
        self,
    ) -> None:
        # 1. Incremental-mode DB reclaims space without full VACUUM
        inc_path = os.path.join(self.tmpdir, "incremental.db")
        inc_conn = sqlite3.connect(inc_path)
        inc_conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        inc_conn.execute("PRAGMA journal_mode=WAL")
        inc_conn.execute("CREATE TABLE events (ts REAL, payload TEXT)")
        now = 1_750_000_000.0
        inc_conn.executemany(
            "INSERT INTO events VALUES(?, ?)",
            [(now - 300.0 + i, "Z" * 2048) for i in range(200)],
        )
        inc_conn.commit()
        inc_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        ceiling = 131072
        traced_inc: list[str] = []
        inc_conn.set_trace_callback(traced_inc.append)
        try:
            res_inc = runtime.prune_sqlite_tables(
                inc_conn,
                ["events"],
                now=now,
                retention_s=86400.0,
                max_db_bytes=ceiling,
                db_path=inc_path,
                batch_size=40,
                max_batches=20,
            )
        finally:
            inc_conn.set_trace_callback(None)

        self.assertGreater(res_inc["size_pruned"], 0)
        self.assertLessEqual(runtime.sqlite_db_bytes(inc_path), ceiling)
        self.assertTrue(
            any("INCREMENTAL_VACUUM" in s.upper() for s in traced_inc)
        )
        self.assertFalse(
            any(s.strip().upper() == "VACUUM" for s in traced_inc)
        )
        inc_conn.close()

        # 2. Legacy DB (auto_vacuum=NONE) falls back to VACUUM once, upgrading to INCREMENTAL
        leg_path = os.path.join(self.tmpdir, "legacy.db")
        leg_conn = sqlite3.connect(leg_path)
        leg_conn.execute("PRAGMA journal_mode=WAL")
        leg_conn.execute("CREATE TABLE events (ts REAL, payload TEXT)")
        leg_conn.executemany(
            "INSERT INTO events VALUES(?, ?)",
            [(now - 300.0 + i, "L" * 2048) for i in range(200)],
        )
        leg_conn.commit()
        leg_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.assertEqual(leg_conn.execute("PRAGMA auto_vacuum").fetchone()[0], 0)

        traced_first: list[str] = []
        leg_conn.set_trace_callback(traced_first.append)
        try:
            runtime.prune_sqlite_tables(
                leg_conn,
                ["events"],
                now=now,
                retention_s=86400.0,
                max_db_bytes=ceiling,
                db_path=leg_path,
                batch_size=40,
                max_batches=20,
            )
        finally:
            leg_conn.set_trace_callback(None)

        self.assertEqual(
            len([s for s in traced_first if s.strip().upper() == "VACUUM"]), 1
        )
        self.assertEqual(leg_conn.execute("PRAGMA auto_vacuum").fetchone()[0], 2)
        self.assertLessEqual(runtime.sqlite_db_bytes(leg_path), ceiling)

        # Subsequent size-cap round on upgraded DB uses incremental_vacuum with zero VACUUM
        leg_conn.executemany(
            "INSERT INTO events VALUES(?, ?)",
            [(now + 100.0 + i, "M" * 2048) for i in range(200)],
        )
        leg_conn.commit()
        leg_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        traced_second: list[str] = []
        leg_conn.set_trace_callback(traced_second.append)
        try:
            runtime.prune_sqlite_tables(
                leg_conn,
                ["events"],
                now=now + 500.0,
                retention_s=86400.0,
                max_db_bytes=ceiling,
                db_path=leg_path,
                batch_size=40,
                max_batches=20,
            )
        finally:
            leg_conn.set_trace_callback(None)

        self.assertTrue(
            any("INCREMENTAL_VACUUM" in s.upper() for s in traced_second)
        )
        self.assertEqual(
            len([s for s in traced_second if s.strip().upper() == "VACUUM"]), 0
        )
        self.assertLessEqual(runtime.sqlite_db_bytes(leg_path), ceiling)
        leg_conn.close()

    def test_sqlite_pruner_reclaims_legacy_freelist_bloat_with_zero_deletes(
        self,
    ) -> None:
        db_path = os.path.join(self.tmpdir, "legacy_freelist.db")
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE events (ts REAL, payload TEXT)")
        now = 1_750_000_000.0
        conn.executemany(
            "INSERT INTO events VALUES(?, ?)",
            [(now - 300.0 + i, "B" * 2048) for i in range(200)],
        )
        conn.commit()
        conn.execute("DELETE FROM events WHERE rowid <= 190")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        ceiling = 100_000
        self.assertEqual(conn.execute("PRAGMA auto_vacuum").fetchone()[0], 0)
        self.assertGreater(conn.execute("PRAGMA freelist_count").fetchone()[0], 0)
        self.assertGreater(runtime.sqlite_db_bytes(db_path), ceiling)
        self.assertLessEqual(runtime._sqlite_live_bytes(conn, db_path), ceiling)

        traced: list[str] = []
        conn.set_trace_callback(traced.append)
        try:
            res = runtime.prune_sqlite_tables(
                conn,
                ["events"],
                now=now,
                retention_s=86400.0,
                max_db_bytes=ceiling,
                db_path=db_path,
                batch_size=40,
                max_batches=20,
            )
        finally:
            conn.set_trace_callback(None)

        self.assertEqual(res["deleted"], 0)
        self.assertEqual(res["size_pruned"], 0)
        self.assertEqual(
            len([s for s in traced if s.strip().upper() == "VACUUM"]), 1
        )
        self.assertEqual(conn.execute("PRAGMA auto_vacuum").fetchone()[0], 2)
        self.assertEqual(conn.execute("PRAGMA freelist_count").fetchone()[0], 0)
        self.assertLessEqual(runtime.sqlite_db_bytes(db_path), ceiling)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 10
        )
        conn.close()

    def test_sqlite_pruner_skips_vacuum_for_compacted_incremental_db_with_protected_rows(
        self,
    ) -> None:
        db_path = os.path.join(self.tmpdir, "compacted_protected.db")
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE inventory (last REAL, payload TEXT)")
        now = 1_750_000_000.0
        conn.executemany(
            "INSERT INTO inventory VALUES(?, ?)",
            [(now - 60.0 - i, "P" * 2048) for i in range(80)],
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        ceiling = 65536
        self.assertEqual(conn.execute("PRAGMA auto_vacuum").fetchone()[0], 2)
        self.assertEqual(conn.execute("PRAGMA freelist_count").fetchone()[0], 0)
        self.assertGreater(runtime.sqlite_db_bytes(db_path), ceiling)

        traced: list[str] = []
        conn.set_trace_callback(traced.append)
        try:
            res = runtime.prune_sqlite_tables(
                conn,
                [("inventory", "last")],
                now=now,
                retention_s=86400.0,
                max_db_bytes=ceiling,
                db_path=db_path,
                batch_size=40,
                max_batches=20,
                table_min_recency_s={"inventory": 3600.0},
            )
        finally:
            conn.set_trace_callback(None)

        self.assertEqual(res["deleted"], 0)
        self.assertEqual(res["size_pruned"], 0)
        self.assertEqual(
            len([s for s in traced if s.strip().upper() == "VACUUM"]), 0
        )
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM inventory").fetchone()[0], 80
        )
        conn.close()

    def test_sqlite_pruner_rejects_invalid_numeric_parameters_without_touching_rows(
        self,
    ) -> None:
        db_path = os.path.join(self.tmpdir, "validate_params.db")
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE events (ts REAL, payload TEXT)")
        now = 1_750_000_000.0
        # Include both very old and recent rows so any accidental DELETE would drop rows.
        rows = [(now - 100_000.0 + i, "P" * 1024) for i in range(10)] + [
            (now - 5.0 + i, "R" * 1024) for i in range(10)
        ]
        conn.executemany("INSERT INTO events VALUES(?, ?)", rows)
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        invalid_non_neg_floats = [
            float("nan"),
            float("inf"),
            float("-inf"),
            -1.0,
            -0.001,
            True,
            False,
        ]
        invalid_finite_floats = [
            float("nan"),
            float("inf"),
            float("-inf"),
            True,
            False,
        ]
        invalid_non_neg_ints = [True, False, 1.5, float("nan"), -1]
        invalid_pos_ints = [True, False, 1.5, float("nan"), 0, -1]

        cases: list[tuple[str, dict[str, object]]] = []
        for bad in invalid_non_neg_floats:
            cases.append((f"retention_s={bad!r}", {"retention_s": bad}))
            cases.append(
                (f"table_retention_s={bad!r}", {"table_retention_s": {"events": bad}})
            )
            cases.append(
                (f"tuple_retention={bad!r}", {"tables": [("events", "ts", bad)]})
            )
            cases.append((f"min_valid_epoch={bad!r}", {"min_valid_epoch": bad}))
            cases.append(
                (
                    f"table_min_recency_s={bad!r}",
                    {"table_min_recency_s": {"events": bad}},
                )
            )
        for bad in invalid_finite_floats:
            cases.append((f"now={bad!r}", {"now": bad}))
        for bad in invalid_non_neg_ints:
            cases.append((f"max_db_bytes={bad!r}", {"max_db_bytes": bad}))
            cases.append((f"table_tiers={bad!r}", {"table_tiers": {"events": bad}}))
        for bad in invalid_pos_ints:
            cases.append((f"batch_size={bad!r}", {"batch_size": bad}))
            cases.append((f"max_batches={bad!r}", {"max_batches": bad}))

        for label, overrides in cases:
            with self.subTest(case=label):
                traced: list[str] = []
                kwargs: dict[str, object] = {
                    "now": now,
                    "retention_s": 3600.0,
                    "max_db_bytes": 1024,
                    "batch_size": 10,
                    "max_batches": 5,
                    "min_valid_epoch": runtime.MIN_SYNCED_EPOCH_S,
                }
                tables = overrides.pop("tables", ["events"])
                kwargs.update(overrides)
                conn.set_trace_callback(traced.append)
                try:
                    with self.assertRaises(ValueError):
                        runtime.prune_sqlite_tables(conn, tables, **kwargs)  # type: ignore[arg-type]
                finally:
                    conn.set_trace_callback(None)
                self.assertEqual(
                    traced,
                    [],
                    f"Expected zero SQL statements before ValueError for {label}, got {traced}",
                )
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 20
                )

        # Finite pre-sync timestamps still trigger clock_unsynced without deleting rows
        for pre_sync_now in (5000.0, 0.0, -10.0):
            with self.subTest(pre_sync_now=pre_sync_now):
                res_skip = runtime.prune_sqlite_tables(
                    conn,
                    ["events"],
                    now=pre_sync_now,
                    retention_s=3600.0,
                    db_path=db_path,
                )
                self.assertTrue(res_skip["skipped"])
                self.assertEqual(res_skip["reason"], "clock_unsynced")
                self.assertEqual(res_skip["deleted"], 0)
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 20
                )

        # max_db_bytes=0 and max_db_bytes=None disable size-cap pruning
        for disabled_cap in (0, None):
            with self.subTest(max_db_bytes=disabled_cap):
                res_no_cap = runtime.prune_sqlite_tables(
                    conn,
                    ["events"],
                    now=now,
                    retention_s=1_000_000.0,
                    max_db_bytes=disabled_cap,
                    db_path=db_path,
                )
                self.assertFalse(res_no_cap["skipped"])
                self.assertEqual(res_no_cap["deleted"], 0)
                self.assertEqual(res_no_cap["size_pruned"], 0)
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 20
                )
        conn.close()

    def test_sqlite_db_bytes_and_live_bytes_ignore_symlinks_fifos_and_dirs(
        self,
    ) -> None:
        db_path = os.path.join(self.tmpdir, "symlink_guard.db")
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE events (ts REAL, payload TEXT)")
        now = 1_750_000_000.0
        conn.executemany(
            "INSERT INTO events VALUES(?, ?)",
            [(now - 10.0 + i, "X" * 128) for i in range(10)],
        )
        conn.commit()

        # Large external file that must never inflate sqlite_db_bytes or _sqlite_live_bytes
        big_external = Path(self.tmpdir) / "external_blob.bin"
        big_external.write_bytes(b"Z" * (256 * 1024))

        base_db_bytes = runtime.sqlite_db_bytes(db_path)
        base_live_bytes = runtime._sqlite_live_bytes(conn, db_path)
        self.assertGreater(base_db_bytes, 0)
        self.assertGreater(base_live_bytes, 0)
        self.assertLess(base_db_bytes, 64 * 1024)

        # 1. Symlinked -wal and -shm pointing to large external file contribute 0 bytes
        wal_path = Path(db_path + "-wal")
        shm_path = Path(db_path + "-shm")
        os.symlink(big_external, wal_path)
        os.symlink(big_external, shm_path)
        try:
            self.assertEqual(runtime.sqlite_db_bytes(db_path), base_db_bytes)
            self.assertEqual(
                runtime._sqlite_live_bytes(conn, db_path), base_live_bytes
            )
            # Remove -wal before SQLite write (keeping symlinked -shm) so SQLite
            # can execute normally while pruner evaluates the byte ceiling.
            wal_path.unlink()
            res = runtime.prune_sqlite_tables(
                conn,
                ["events"],
                now=now,
                retention_s=86400.0,
                max_db_bytes=128 * 1024,
                db_path=db_path,
            )
            self.assertEqual(res["size_pruned"], 0)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 10
            )
        finally:
            wal_path.unlink(missing_ok=True)
            shm_path.unlink(missing_ok=True)

        # 2. FIFO sidecars contribute 0 bytes without blocking
        os.mkfifo(wal_path)
        os.mkfifo(shm_path)
        try:
            t0 = time.monotonic()
            self.assertEqual(runtime.sqlite_db_bytes(db_path), base_db_bytes)
            self.assertEqual(
                runtime._sqlite_live_bytes(conn, db_path), base_live_bytes
            )
            self.assertLess(time.monotonic() - t0, 0.5)
        finally:
            wal_path.unlink(missing_ok=True)
            shm_path.unlink(missing_ok=True)

        # 3. Directory sidecars contribute 0 bytes
        wal_path.mkdir()
        shm_path.mkdir()
        try:
            self.assertEqual(runtime.sqlite_db_bytes(db_path), base_db_bytes)
            self.assertEqual(
                runtime._sqlite_live_bytes(conn, db_path), base_live_bytes
            )
        finally:
            wal_path.rmdir()
            shm_path.rmdir()

        # 4. Symlinked database file pointing to a real DB contributes 0 bytes
        sym_db = Path(self.tmpdir) / "sym_target.db"
        os.symlink(db_path, sym_db)
        sym_conn = sqlite3.connect(str(sym_db))
        try:
            self.assertEqual(runtime.sqlite_db_bytes(sym_db), 0)
            self.assertEqual(runtime._sqlite_live_bytes(sym_conn, sym_db), 0)
        finally:
            sym_conn.close()
            sym_db.unlink(missing_ok=True)

        conn.close()

    def test_runtime_direct_script_import_fallback_resolves_validation(self) -> None:
        lab_dir = REPO_ROOT / "deck" / "lab"
        script = (
            "import sqlite3, sys\n"
            f"sys.path = [{str(lab_dir)!r}] + [p for p in sys.path if p != {str(REPO_ROOT)!r}]\n"
            "import runtime\n"
            "conn = sqlite3.connect(':memory:')\n"
            "conn.execute('CREATE TABLE t (ts REAL)')\n"
            "try:\n"
            "    runtime.prune_sqlite_tables(conn, ['t'], now=1_750_000_000.0, retention_s=float('nan'))\n"
            "except ValueError:\n"
            "    print('OK')\n"
            "else:\n"
            "    raise SystemExit('expected ValueError')\n"
        )
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=self.tmpdir,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Direct script import failed: stdout={proc.stdout!r} stderr={proc.stderr!r}",
        )
        self.assertEqual(proc.stdout.strip(), "OK")


class TestBoundedWifiPhyAndSensorProbe(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="lab_bounded_test_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_init_lab_db_enables_incremental_auto_vacuum(self) -> None:
        db_path = os.path.join(self.tmpdir, "wifi_phy_autovac.db")
        conn = wifi_phy_probe.init_lab_db(db_path)
        try:
            self.assertEqual(conn.execute("PRAGMA auto_vacuum").fetchone()[0], 2)
        finally:
            conn.close()

    def test_wifi_phy_probe_creates_ts_indexes_used_by_prune_queries(self) -> None:
        db_path = os.path.join(self.tmpdir, "wifi_phy_idx.db")
        conn = wifi_phy_probe.init_lab_db(db_path)
        try:
            indexes = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                ).fetchall()
            }
            for tbl in wifi_phy_probe.LAB_DB_TABLES:
                idx_name = f"idx_{tbl}_ts"
                self.assertIn(idx_name, indexes)
                ret_plan = " ".join(
                    str(r[-1])
                    for r in conn.execute(
                        f"EXPLAIN QUERY PLAN SELECT rowid FROM {tbl} WHERE ts < ? LIMIT ?",
                        (1_750_000_000.0, 100),
                    ).fetchall()
                )
                self.assertIn(idx_name, ret_plan)
                cap_plan = " ".join(
                    str(r[-1])
                    for r in conn.execute(
                        f"EXPLAIN QUERY PLAN SELECT rowid FROM {tbl} ORDER BY ts ASC, rowid ASC LIMIT ?",
                        (100,),
                    ).fetchall()
                )
                self.assertIn(idx_name, cap_plan)
        finally:
            conn.close()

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
            self.assertNotIn("/data/adb/edge-core", path_val, f"{label} leaked into /data/adb/edge-core")

        # Shared hardware ALSA arbitration lock must remain untouched for talk_ptt.py coordination
        self.assertEqual(acoustic_probe.ALSA_LOCK, "/root/deck/alsa_pcm0c8.lock")

    def test_direct_script_execution_chroot_style(self) -> None:
        scripts = [
            REPO_ROOT / "deck" / "lab" / "wifi_phy_probe.py",
            REPO_ROOT / "deck" / "lab" / "wifi_motion_lab.py",
            REPO_ROOT / "deck" / "lab" / "lte_phy_tap.py",
            REPO_ROOT / "deck" / "lab" / "standalone_diag_probe.py",
            REPO_ROOT / "deck" / "lab" / "acoustic_probe.py",
            REPO_ROOT / "deck" / "lab" / "sensor_probe" / "fusion_daemon.py",
            REPO_ROOT / "deck" / "lab" / "rtl_sdr" / "capture.py",
            REPO_ROOT / "deck" / "lab" / "gnss_probe" / "gates.py",
            REPO_ROOT / "deck" / "lab" / "rtl_sdr" / "gates.py",
            REPO_ROOT / "deck" / "lab" / "vault_sentinel" / "gates.py",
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


_BOUNDED_GUARD_TOKENS = frozenset(
    {
        "copy_truncate_rotate",
        "enforce_out_cap",
        "max_bytes",
        "max_file_bytes",
        "max_total_bytes",
        "cap_bytes",
        "RotatingJsonlWriter",
    }
)


def _call_open_mode(node: ast.Call) -> str | None:
    if not (isinstance(node.func, ast.Name) and node.func.id == "open"):
        return None
    if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
        if isinstance(node.args[1].value, str):
            return node.args[1].value
    for kw in node.keywords:
        if kw.arg == "mode" and isinstance(kw.value, ast.Constant):
            if isinstance(kw.value.value, str):
                return kw.value.value
    return None


def _subtree_has_bounded_guard(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and sub.id in _BOUNDED_GUARD_TOKENS:
            return True
        if isinstance(sub, ast.Attribute) and sub.attr in _BOUNDED_GUARD_TOKENS:
            return True
        if isinstance(sub, ast.arg) and sub.arg in _BOUNDED_GUARD_TOKENS:
            return True
    return False


def _subtree_mentions_json(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Attribute) and sub.attr in ("dumps", "dump"):
            return True
        if isinstance(sub, ast.Name) and "json" in sub.id.lower():
            return True
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            if ".jsonl" in sub.value.lower():
                return True
    return False


def find_lab_drift_violations(source: str, rel_path: str) -> list[str]:
    """Return structural drift violations for a non-runtime module under deck/lab/."""
    tree = ast.parse(source, filename=rel_path)
    violations: list[str] = []

    parent_map: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parent_map[child] = parent

    def _enclosing_scope(node: ast.AST) -> ast.AST:
        cur: ast.AST | None = node
        enclosing_fn: ast.AST | None = None
        while cur is not None:
            if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)) and enclosing_fn is None:
                enclosing_fn = cur
            if isinstance(cur, ast.ClassDef):
                return cur
            cur = parent_map.get(cur)
        return enclosing_fn if enclosing_fn is not None else tree

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            is_flock = (
                isinstance(node.func, ast.Attribute) and node.func.attr == "flock"
            ) or (isinstance(node.func, ast.Name) and node.func.id == "flock")
            if is_flock:
                violations.append(
                    f"{rel_path}:{node.lineno}: raw flock() call outside deck/lab/runtime.py"
                )
                continue

            mode = _call_open_mode(node)
            if mode is not None and "a" in mode:
                scope = _enclosing_scope(node)
                scope_name = getattr(scope, "name", "")
                is_jsonl_context = (
                    "jsonl" in scope_name.lower() or _subtree_mentions_json(scope)
                )
                if is_jsonl_context and not _subtree_has_bounded_guard(scope):
                    violations.append(
                        f"{rel_path}:{node.lineno}: unbounded open(..., {mode!r}) JSONL appender outside deck/lab/runtime.py"
                    )

    return violations


class TestExpandedRuntimeAndGates(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="lab_unified_test_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_power_profile_single_instance_lock_rejects_symlink_and_uses_0600(self) -> None:
        target = Path(self.tmpdir) / "victim.txt"
        target.write_text("ORIGINAL_SECRET\n", encoding="utf-8")
        sym_lock = Path(self.tmpdir) / "power.lock"
        os.symlink(target, sym_lock)

        lock = power_io_utils.SingleInstanceLock(str(sym_lock))
        with self.assertRaises(power_io_utils.LockBusyError) as ctx:
            lock.acquire()
        self.assertEqual(ctx.exception.reason, "STANDBY_LOCK_UNSAFE_SYMLINK")
        self.assertEqual(target.read_text(encoding="utf-8"), "ORIGINAL_SECRET\n")
        self.assertFalse(lock.locked)

        reg_lock_path = Path(self.tmpdir) / "regular.lock"
        reg_lock = power_io_utils.SingleInstanceLock(str(reg_lock_path))
        reg_lock.acquire()
        try:
            self.assertTrue(reg_lock.locked)
            mode = stat.S_IMODE(os.stat(reg_lock_path).st_mode)
            self.assertEqual(mode, 0o600)
        finally:
            reg_lock.release()
        self.assertFalse(reg_lock.locked)

    def test_runtime_shared_io_and_rss_primitives(self) -> None:
        self.assertRegex(runtime.utc_iso(0.0), r"^1970-01-01T00:00:00Z$")
        self.assertTrue(runtime.is_opt_in_enabled("DECK_TEST_OPT", env={"DECK_TEST_OPT": "1"}))
        self.assertFalse(runtime.is_opt_in_enabled("DECK_TEST_OPT", env={"DECK_TEST_OPT": "0"}))

        json_path = Path(self.tmpdir) / "state.json"
        runtime.write_json_atomic(json_path, {"b": 2, "a": 1}, mode=0o640)
        self.assertEqual(stat.S_IMODE(os.stat(json_path).st_mode), 0o640)
        self.assertEqual(runtime.load_json_opt(json_path), {"a": 1, "b": 2})
        self.assertIsNone(runtime.load_json_opt(Path(self.tmpdir) / "missing.json"))

        # Failed serialization cleans up temporary file
        before_files = set(os.listdir(self.tmpdir))
        with self.assertRaises(TypeError):
            runtime.write_json_atomic(Path(self.tmpdir) / "bad.json", {"bad": object()})
        self.assertEqual(set(os.listdir(self.tmpdir)), before_files)

        jsonl_path = Path(self.tmpdir) / "events.jsonl"
        runtime.append_jsonl(jsonl_path, {"seq": 1}, max_total_bytes=4096)
        runtime.append_jsonl(jsonl_path, {"seq": 2}, max_total_bytes=4096)
        self.assertEqual(runtime.load_jsonl(jsonl_path), [{"seq": 1}, {"seq": 2}])
        with open(jsonl_path, "a", encoding="utf-8") as fh:
            fh.write("{not-json\n")
        with self.assertRaises(json.JSONDecodeError):
            runtime.load_jsonl(jsonl_path, skip_invalid=False)
        self.assertEqual(
            runtime.load_jsonl(jsonl_path, skip_invalid=True),
            [{"seq": 1}, {"seq": 2}],
        )

        # Exclusive lock fd wrapper rejects symlinks and enforces contention
        lock_path = Path(self.tmpdir) / "excl.lock"
        fd = runtime.acquire_exclusive_lock(lock_path)
        self.assertIsNotNone(fd)
        try:
            self.assertIsNone(runtime.acquire_exclusive_lock(lock_path))
            self.assertTrue(runtime.is_lock_held(lock_path))
        finally:
            runtime.release_exclusive_lock(fd)
        self.assertFalse(runtime.is_lock_held(lock_path))

        # Fake /proc RSS measurement
        fake_proc = Path(self.tmpdir) / "proc"
        my_pid = str(os.getpid())
        (fake_proc / my_pid).mkdir(parents=True)
        (fake_proc / my_pid / "cmdline").write_bytes(b"python3\0test_runner.py\0")
        (fake_proc / my_pid / "status").write_text("Name:\tpython3\nVmRSS:\t20480 kB\n", encoding="utf-8")
        (fake_proc / "99999").mkdir(parents=True)
        (fake_proc / "99999" / "cmdline").write_bytes(b"python3\0deck/rf_collector.py\0")
        (fake_proc / "99999" / "status").write_text("Name:\tpython3\nVmRSS:\t10240 kB\n", encoding="utf-8")
        self.assertEqual(runtime.measure_self_rss_mb(fake_proc), 20.0)
        total_mb, per_proc = runtime.measure_pipeline_rss_mb(fake_proc, patterns=("rf_collector.py",))
        self.assertEqual(total_mb, 30.0)
        self.assertEqual(len(per_proc), 2)

    def test_atomic_write_cleans_up_temp_file_on_base_exception(self) -> None:
        class _FakeWorkerShutdown(BaseException):
            pass

        exc_types = (_FakeWorkerShutdown, KeyboardInterrupt, SystemExit)
        hook_names = ("fsync", "chmod", "replace")

        for exc_type in exc_types:
            for hook_name in hook_names:
                with self.subTest(writer="atomic_write_text", exc=exc_type.__name__, hook=hook_name):
                    case_dir = Path(self.tmpdir) / f"text_{exc_type.__name__}_{hook_name}"
                    case_dir.mkdir()
                    existing = case_dir / "existing.txt"
                    existing.write_text("original\n", encoding="utf-8")
                    fresh = case_dir / "fresh.txt"

                    def _raise_base(*_args, _exc_type=exc_type) -> None:
                        raise _exc_type("interrupted")

                    with mock.patch.object(runtime.os, hook_name, side_effect=_raise_base):
                        with self.assertRaises(exc_type):
                            runtime.atomic_write_text(existing, "updated\n", mode=0o640)
                        with self.assertRaises(exc_type):
                            runtime.atomic_write_text(fresh, "created\n", mode=0o640)

                    self.assertEqual(existing.read_text(encoding="utf-8"), "original\n")
                    self.assertFalse(fresh.exists())
                    leftovers = [p.name for p in case_dir.iterdir() if p.name.startswith(".tmp_lab_")]
                    self.assertEqual(leftovers, [])

                with self.subTest(writer="write_json_atomic", exc=exc_type.__name__, hook=hook_name):
                    case_dir = Path(self.tmpdir) / f"json_{exc_type.__name__}_{hook_name}"
                    case_dir.mkdir()
                    existing = case_dir / "state.json"
                    existing.write_text('{"v": 1}\n', encoding="utf-8")
                    fresh = case_dir / "fresh.json"

                    def _raise_base_json(*_args, _exc_type=exc_type) -> None:
                        raise _exc_type("interrupted")

                    with mock.patch.object(runtime.os, hook_name, side_effect=_raise_base_json):
                        with self.assertRaises(exc_type):
                            runtime.write_json_atomic(existing, {"v": 2}, mode=0o640)
                        with self.assertRaises(exc_type):
                            runtime.write_json_atomic(fresh, {"v": 3}, mode=0o640)

                    self.assertEqual(runtime.load_json_opt(existing), {"v": 1})
                    self.assertFalse(fresh.exists())
                    leftovers = [p.name for p in case_dir.iterdir() if p.name.startswith(".tmp_lab_")]
                    self.assertEqual(leftovers, [])

    def test_atomic_write_refuses_symlinks_and_broken_symlinks(self) -> None:
        case_dir = Path(self.tmpdir) / "symlink_refusal"
        case_dir.mkdir()
        victim = case_dir / "victim.txt"
        victim.write_text("do-not-touch\n", encoding="utf-8")

        valid_link = case_dir / "valid_link.json"
        os.symlink(victim, valid_link)
        broken_target = case_dir / "missing_target.json"
        broken_link = case_dir / "broken_link.json"
        os.symlink(broken_target, broken_link)

        for label, writer, payload in (
            ("atomic_write_text", runtime.atomic_write_text, "overwrite\n"),
            ("write_json_atomic", runtime.write_json_atomic, {"pwned": True}),
        ):
            for link_path in (valid_link, broken_link):
                with self.subTest(writer=label, link=link_path.name):
                    with self.assertRaises(OSError) as ctx:
                        writer(link_path, payload)
                    self.assertEqual(ctx.exception.errno, errno.ELOOP)
                    self.assertEqual(victim.read_text(encoding="utf-8"), "do-not-touch\n")
                    self.assertTrue(os.path.islink(link_path))
                    self.assertFalse(broken_target.exists())
                    leftovers = [
                        p.name for p in case_dir.iterdir() if p.name.startswith(".tmp_lab_")
                    ]
                    self.assertEqual(leftovers, [])

        # TOCTOU swap: target becomes a symlink between initial check and os.replace
        swap_target = case_dir / "toctou_target.txt"
        real_fsync = os.fsync

        def _swap_during_fsync(fd: int) -> None:
            real_fsync(fd)
            if not os.path.islink(swap_target):
                os.symlink(victim, swap_target)

        with mock.patch.object(runtime.os, "fsync", side_effect=_swap_during_fsync):
            with self.assertRaises(OSError) as ctx:
                runtime.atomic_write_text(swap_target, "race-write\n")
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertEqual(victim.read_text(encoding="utf-8"), "do-not-touch\n")
        leftovers = [p.name for p in case_dir.iterdir() if p.name.startswith(".tmp_lab_")]
        self.assertEqual(leftovers, [])

    def test_atomic_write_uses_exclusive_0o600_temp_files_and_retries_collision(self) -> None:
        case_dir = Path(self.tmpdir) / "exclusive_0o600"
        case_dir.mkdir()
        target_txt = case_dir / "secret.txt"
        target_json = case_dir / "secret.json"

        observed_flags: list[int] = []
        observed_tmp_modes: list[int] = []
        real_open = os.open
        real_replace = os.replace

        def _spy_open(path: str, flags: int, mode: int = 0o777, *args, **kwargs) -> int:
            observed_flags.append(flags)
            return real_open(path, flags, mode, *args, **kwargs)

        def _spy_replace(src: str, dst: str) -> None:
            observed_tmp_modes.append(stat.S_IMODE(os.lstat(src).st_mode))
            real_replace(src, dst)

        with (
            mock.patch.object(runtime.os, "open", side_effect=_spy_open),
            mock.patch.object(runtime.os, "replace", side_effect=_spy_replace),
        ):
            runtime.atomic_write_text(target_txt, "hello\n")
            runtime.write_json_atomic(target_json, {"k": "v"})

        expected_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        self.assertEqual(len(observed_flags), 2)
        for fl in observed_flags:
            self.assertEqual(fl & expected_flags, expected_flags)
        self.assertEqual(observed_tmp_modes, [0o600, 0o600])
        self.assertEqual(stat.S_IMODE(os.stat(target_txt).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(target_json).st_mode), 0o600)

        # Retry on FileExistsError without modifying or unlinking the colliding file
        collision_dir = Path(self.tmpdir) / "collision_retry"
        collision_dir.mkdir()
        colliding_tmp = collision_dir / f".tmp_lab_{os.getpid()}_aaaaaaaa.tmp"
        colliding_tmp.write_text("preexisting\n", encoding="utf-8")
        collision_target = collision_dir / "out.txt"

        fake_uuids = [
            mock.Mock(hex="aaaaaaaa000000000000000000000000"),
            mock.Mock(hex="bbbbbbbb000000000000000000000000"),
        ]
        with mock.patch.object(runtime.uuid, "uuid4", side_effect=fake_uuids):
            runtime.atomic_write_text(collision_target, "fresh\n")

        self.assertEqual(collision_target.read_text(encoding="utf-8"), "fresh\n")
        self.assertEqual(colliding_tmp.read_text(encoding="utf-8"), "preexisting\n")

    def test_atomic_write_closes_fd_and_unlinks_tmp_on_fdopen_failure(self) -> None:
        case_dir = Path(self.tmpdir) / "fdopen_failure"
        case_dir.mkdir()
        target = case_dir / "out.txt"
        opened_fds: list[int] = []
        closed_fds: list[int] = []
        real_open = os.open
        real_close = os.close

        def _spy_open(path: str, flags: int, mode: int = 0o777, *args, **kwargs) -> int:
            fd = real_open(path, flags, mode, *args, **kwargs)
            opened_fds.append(fd)
            return fd

        def _spy_close(fd: int) -> None:
            closed_fds.append(fd)
            real_close(fd)

        with (
            mock.patch.object(runtime.os, "open", side_effect=_spy_open),
            mock.patch.object(
                runtime.os,
                "fdopen",
                side_effect=OSError(errno.EMFILE, "Too many open files"),
            ),
            mock.patch.object(runtime.os, "close", side_effect=_spy_close),
        ):
            with self.assertRaises(OSError) as ctx:
                runtime.atomic_write_text(target, "data\n")

        self.assertEqual(ctx.exception.errno, errno.EMFILE)
        self.assertEqual(len(opened_fds), 1)
        self.assertEqual(closed_fds, opened_fds)
        self.assertFalse(target.exists())
        self.assertEqual(list(case_dir.iterdir()), [])

    def test_atomic_write_bytes_and_read_regular_file_bytes_guards(self) -> None:
        case_dir = Path(self.tmpdir) / "guarded_binary_io"
        case_dir.mkdir()

        # Round-trip valid binary payload
        bin_path = case_dir / "payload.bin"
        payload = b"\x00RIFF\x24\x00\x00\x00WAVEfmt \xff\xfe"
        runtime.atomic_write_bytes(bin_path, payload)
        self.assertEqual(
            runtime.read_regular_file_bytes(bin_path, max_bytes=len(payload)),
            payload,
        )
        self.assertEqual(stat.S_IMODE(os.stat(bin_path).st_mode), 0o600)

        # atomic_write_bytes refuses valid and broken symlinks with ELOOP and leaves target intact
        victim = case_dir / "victim.bin"
        victim.write_bytes(b"KEEP-ME")
        valid_link = case_dir / "valid_link.bin"
        os.symlink(victim, valid_link)
        broken_target = case_dir / "missing_target.bin"
        broken_link = case_dir / "broken_link.bin"
        os.symlink(broken_target, broken_link)

        for link_path in (valid_link, broken_link):
            with self.assertRaises(OSError) as ctx:
                runtime.atomic_write_bytes(link_path, b"OVERWRITE")
            self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertEqual(victim.read_bytes(), b"KEEP-ME")
        self.assertFalse(broken_target.exists())

        # atomic_write_bytes cleans up temp files on failure
        with mock.patch.object(runtime.os, "replace", side_effect=OSError(errno.EIO, "io fail")):
            with self.assertRaises(OSError):
                runtime.atomic_write_bytes(bin_path, b"NEW-DATA")
        self.assertEqual(bin_path.read_bytes(), payload)
        self.assertEqual([p.name for p in case_dir.iterdir() if p.name.startswith(".tmp_lab_")], [])

        # read_regular_file_bytes rejects symlink leaf and symlink parent directory with ELOOP
        with self.assertRaises(OSError) as ctx:
            runtime.read_regular_file_bytes(valid_link, max_bytes=1024)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)

        real_sub = case_dir / "real_sub"
        real_sub.mkdir()
        nested = real_sub / "ok.bin"
        nested.write_bytes(b"1234")
        sym_sub = case_dir / "sym_sub"
        os.symlink(real_sub, sym_sub)
        with self.assertRaises(OSError) as ctx:
            runtime.read_regular_file_bytes(sym_sub / "ok.bin", max_bytes=1024)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)

        # read_regular_file_bytes rejects directory, FIFO, and device node immediately without blocking
        with self.assertRaises(OSError) as ctx:
            runtime.read_regular_file_bytes(real_sub, max_bytes=1024)
        self.assertEqual(ctx.exception.errno, errno.EISDIR)

        fifo_path = case_dir / "pipe.fifo"
        os.mkfifo(fifo_path)
        with self.assertRaises(OSError) as ctx:
            runtime.read_regular_file_bytes(fifo_path, max_bytes=1024)
        self.assertEqual(ctx.exception.errno, errno.EINVAL)

        if os.path.exists("/dev/null"):
            with self.assertRaises(OSError) as ctx:
                runtime.read_regular_file_bytes("/dev/null", max_bytes=1024)
            self.assertEqual(ctx.exception.errno, errno.EINVAL)

        # read_regular_file_bytes enforces max_bytes via both fstat and bounded read loop
        with self.assertRaises(ValueError):
            runtime.read_regular_file_bytes(bin_path, max_bytes=len(payload) - 1)
        for bad_cap in (-1, True, False, 1.5, "10"):
            with self.assertRaises(ValueError):
                runtime.read_regular_file_bytes(bin_path, max_bytes=bad_cap)  # type: ignore[arg-type]

        real_fstat = os.fstat

        def _fake_small_fstat(fd: int) -> object:
            st = real_fstat(fd)
            return os.stat_result(
                (st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid, 1, st.st_atime, st.st_mtime, st.st_ctime)
            )

        with mock.patch.object(runtime.os, "fstat", side_effect=_fake_small_fstat):
            with self.assertRaises(ValueError):
                runtime.read_regular_file_bytes(bin_path, max_bytes=len(payload) - 1)

    def test_read_bounded_regular_file_guards_procfs_and_size_caps(self) -> None:
        case_dir = Path(self.tmpdir) / "bounded_regular_file"
        case_dir.mkdir()

        reg_path = case_dir / "sample.bin"
        payload = b"TBX704V_BOUNDED_PAYLOAD_0123456789"
        reg_path.write_bytes(payload)

        data, err = runtime.read_bounded_regular_file(reg_path, max_bytes=len(payload))
        self.assertIsNone(err)
        self.assertEqual(data, payload)

        empty_path = case_dir / "empty.bin"
        empty_path.write_bytes(b"")
        data_empty, err_empty = runtime.read_bounded_regular_file(empty_path, max_bytes=0)
        self.assertIsNone(err_empty)
        self.assertEqual(data_empty, b"")

        for bad_cap in (-1, True, False, 1.5, "10"):
            with self.assertRaises(ValueError):
                runtime.read_bounded_regular_file(reg_path, max_bytes=bad_cap)  # type: ignore[arg-type]

        # Missing file
        missing_path = case_dir / "missing.bin"
        data_m, err_m = runtime.read_bounded_regular_file(missing_path, max_bytes=1024)
        self.assertIsNone(data_m)
        self.assertEqual(err_m, f"MISSING_FILE:{missing_path}")

        # Symlink
        sym_path = case_dir / "sym.bin"
        os.symlink(reg_path, sym_path)
        data_s, err_s = runtime.read_bounded_regular_file(sym_path, max_bytes=1024)
        self.assertIsNone(data_s)
        self.assertEqual(err_s, f"UNSAFE_SYMLINK:{sym_path}")

        # Directory, FIFO, and device node rejected immediately without blocking
        sub_dir = case_dir / "subdir"
        sub_dir.mkdir()
        data_d, err_d = runtime.read_bounded_regular_file(sub_dir, max_bytes=1024)
        self.assertIsNone(data_d)
        self.assertEqual(err_d, f"NOT_REGULAR_FILE:{sub_dir}")

        fifo_path = case_dir / "pipe.fifo"
        os.mkfifo(fifo_path)
        t0 = time.monotonic()
        data_f, err_f = runtime.read_bounded_regular_file(fifo_path, max_bytes=1024)
        elapsed = time.monotonic() - t0
        self.assertIsNone(data_f)
        self.assertEqual(err_f, f"NOT_REGULAR_FILE:{fifo_path}")
        self.assertLess(elapsed, 0.05)

        if os.path.exists("/dev/null"):
            data_dev, err_dev = runtime.read_bounded_regular_file("/dev/null", max_bytes=1024)
            self.assertIsNone(data_dev)
            self.assertEqual(err_dev, "NOT_REGULAR_FILE:/dev/null")

        # Disk file exceeding max_bytes caught by early fstat check
        data_big, err_big = runtime.read_bounded_regular_file(reg_path, max_bytes=len(payload) - 1)
        self.assertIsNone(data_big)
        self.assertTrue(str(err_big).startswith("FILE_TOO_LARGE:"), err_big)

        # Simulated procfs file (st_size == 0, S_ISREG == True): succeeds under cap, fails over cap
        real_fstat = os.fstat

        def _fake_procfs_fstat(fd: int) -> object:
            st = real_fstat(fd)
            return os.stat_result(
                (st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid, 0, st.st_atime, st.st_mtime, st.st_ctime)
            )

        with mock.patch.object(runtime.os, "fstat", side_effect=_fake_procfs_fstat):
            data_p_ok, err_p_ok = runtime.read_bounded_regular_file(reg_path, max_bytes=len(payload))
            self.assertIsNone(err_p_ok)
            self.assertEqual(data_p_ok, payload)

            data_p_big, err_p_big = runtime.read_bounded_regular_file(
                reg_path, max_bytes=len(payload) - 1
            )
            self.assertIsNone(data_p_big)
            self.assertTrue(str(err_p_big).startswith("FILE_TOO_LARGE:"), err_p_big)

        # TOCTOU open errors & read errors preserve structured tokens
        with mock.patch.object(
            runtime.os, "open", side_effect=OSError(errno.ELOOP, "Too many symbolic links")
        ):
            _, err_eloop = runtime.read_bounded_regular_file(reg_path, max_bytes=1024)
            self.assertEqual(err_eloop, f"UNSAFE_SYMLINK:{reg_path}")

        with mock.patch.object(
            runtime.os, "open", side_effect=PermissionError(errno.EACCES, "Permission denied")
        ):
            _, err_eacces = runtime.read_bounded_regular_file(reg_path, max_bytes=1024)
            self.assertEqual(err_eacces, f"OPEN_ERROR:{errno.EACCES}:{reg_path}")

        with mock.patch.object(runtime.os, "read", side_effect=OSError(errno.EIO, "I/O error")):
            _, err_eio = runtime.read_bounded_regular_file(reg_path, max_bytes=1024)
            self.assertEqual(err_eio, f"READ_ERROR:{errno.EIO}:{reg_path}")

        # Real /proc/version (if present) reads cleanly despite st_size == 0
        if os.path.exists("/proc/version"):
            proc_ver_bytes, proc_ver_err = runtime.read_bounded_regular_file(
                "/proc/version", max_bytes=64 * 1024
            )
            self.assertIsNone(proc_ver_err)
            self.assertIsNotNone(proc_ver_bytes)
            self.assertTrue(len(proc_ver_bytes or b"") > 0)

    def test_shared_gates_engine(self) -> None:
        out_dir = Path(self.tmpdir) / "gates_out"
        out_dir.mkdir()
        pending = lab_gates.evaluate_soak_gate(
            out_dir, gate_number=2, gate_name="soak_test"
        )
        self.assertEqual(pending["status"], "PENDING")

        runtime.write_json_atomic(
            out_dir / "latest_soak.json",
            {
                "status": "PASS",
                "duration_nominal_sec": 1200.0,
                "peak_total_rss_mb": 180.0,
                "new_oom_events": [],
            },
        )
        passed = lab_gates.evaluate_soak_gate(
            out_dir, gate_number=2, gate_name="soak_test"
        )
        self.assertEqual(passed["status"], "PASS")
        report = lab_gates.assemble_gate_report(
            out_dir,
            [{"gate": 1, "name": "g1", "status": "PASS", "reason": "ok"}, passed],
            ready_reason="ready",
            targets=["deck/example.py"],
        )
        self.assertTrue(report["graduation_ready"])
        self.assertEqual(report["gates"][-1]["status"], "READY")

    def test_load_json_with_status_and_soak_gate_distinguish_missing_and_invalid_reports(
        self,
    ) -> None:
        self.assertIn("load_json_with_status", runtime.__all__)
        self.assertIn("JsonLoadResult", runtime.__all__)
        self.assertIn("JSON_LOAD_OK", runtime.__all__)
        self.assertIn("JSON_LOAD_MISSING", runtime.__all__)
        self.assertIn("JSON_LOAD_ERROR", runtime.__all__)

        base = Path(self.tmpdir) / "soak_faults"
        base.mkdir()

        # 1. Missing report -> PENDING with existing reason format
        missing_dir = base / "missing"
        missing_dir.mkdir()
        missing_path = missing_dir / "latest_soak.json"
        missing_load = runtime.load_json_with_status(missing_path)
        self.assertEqual(missing_load.status, runtime.JSON_LOAD_MISSING)
        self.assertIsNone(missing_load.data)
        pending = lab_gates.evaluate_soak_gate(
            missing_dir, gate_number=3, gate_name="soak_missing"
        )
        self.assertEqual(pending["status"], "PENDING")
        self.assertEqual(pending["reason"], f"no soak report found at {missing_path}")

        # 2. Truncated / corrupt JSON -> FAIL
        corrupt_dir = base / "corrupt"
        corrupt_dir.mkdir()
        (corrupt_dir / "latest_soak.json").write_text('{"status": "PASS"', encoding="utf-8")
        corrupt_res = lab_gates.evaluate_soak_gate(
            corrupt_dir, gate_number=3, gate_name="soak_corrupt"
        )
        self.assertEqual(corrupt_res["status"], "FAIL")
        self.assertIn("invalid JSON", corrupt_res["reason"])

        # 3. Empty JSON object {} -> valid dict, fails field validation (NOT PENDING)
        empty_dir = base / "empty_obj"
        empty_dir.mkdir()
        (empty_dir / "latest_soak.json").write_text("{}\n", encoding="utf-8")
        empty_load = runtime.load_json_with_status(empty_dir / "latest_soak.json")
        self.assertEqual(empty_load.status, runtime.JSON_LOAD_OK)
        self.assertEqual(empty_load.data, {})
        empty_res = lab_gates.evaluate_soak_gate(
            empty_dir, gate_number=3, gate_name="soak_empty"
        )
        self.assertEqual(empty_res["status"], "FAIL")
        self.assertIn("soak status=None", empty_res["reason"])

        # 4. Non-dict JSON (array) -> FAIL
        array_dir = base / "array"
        array_dir.mkdir()
        (array_dir / "latest_soak.json").write_text("[1, 2, 3]\n", encoding="utf-8")
        array_res = lab_gates.evaluate_soak_gate(
            array_dir, gate_number=3, gate_name="soak_array"
        )
        self.assertEqual(array_res["status"], "FAIL")
        self.assertIn("expected JSON object", array_res["reason"])

        # 5. Leaf symlink (both valid target and broken symlink) -> FAIL
        valid_target = base / "valid_target.json"
        runtime.write_json_atomic(
            valid_target,
            {
                "status": "PASS",
                "duration_nominal_sec": 1200.0,
                "peak_total_rss_mb": 150.0,
                "new_oom_events": [],
            },
        )
        sym_dir = base / "symlink_valid"
        sym_dir.mkdir()
        os.symlink(valid_target, sym_dir / "latest_soak.json")
        sym_res = lab_gates.evaluate_soak_gate(
            sym_dir, gate_number=3, gate_name="soak_symlink"
        )
        self.assertEqual(sym_res["status"], "FAIL")
        self.assertIn("symlink", sym_res["reason"].lower())

        broken_sym_dir = base / "symlink_broken"
        broken_sym_dir.mkdir()
        os.symlink(base / "does_not_exist.json", broken_sym_dir / "latest_soak.json")
        broken_sym_res = lab_gates.evaluate_soak_gate(
            broken_sym_dir, gate_number=3, gate_name="soak_broken_symlink"
        )
        self.assertEqual(broken_sym_res["status"], "FAIL")
        self.assertIn("symlink", broken_sym_res["reason"].lower())

        # 6. Directory path (non-regular file) -> FAIL
        dir_case = base / "dir_case"
        dir_case.mkdir()
        (dir_case / "latest_soak.json").mkdir()
        dir_res = lab_gates.evaluate_soak_gate(
            dir_case, gate_number=3, gate_name="soak_dir"
        )
        self.assertEqual(dir_res["status"], "FAIL")
        self.assertIn("not a regular file", dir_res["reason"])

        # 7. Oversized file above DEFAULT_MAX_JSON_READ_BYTES -> FAIL
        oversized_dir = base / "oversized"
        oversized_dir.mkdir()
        oversized_path = oversized_dir / "latest_soak.json"
        padding = "a" * (runtime.DEFAULT_MAX_JSON_READ_BYTES + 16)
        oversized_path.write_text(f'{{"pad": "{padding}"}}\n', encoding="utf-8")
        oversized_res = lab_gates.evaluate_soak_gate(
            oversized_dir, gate_number=3, gate_name="soak_oversized"
        )
        self.assertEqual(oversized_res["status"], "FAIL")
        self.assertIn("byte limit", oversized_res["reason"])

        # 8. ENOTDIR (non-directory parent) -> FAIL
        not_a_dir = base / "not_a_dir"
        not_a_dir.write_text("file\n", encoding="utf-8")
        enotdir_res = lab_gates.evaluate_soak_gate(
            not_a_dir, gate_number=3, gate_name="soak_enotdir"
        )
        self.assertEqual(enotdir_res["status"], "FAIL")
        self.assertIn("cannot stat", enotdir_res["reason"])

        # 9. EACCES permission error -> FAIL (skip if running as root)
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            eacces_dir = base / "eacces"
            eacces_dir.mkdir()
            eacces_path = eacces_dir / "latest_soak.json"
            eacces_path.write_text('{"status": "PASS"}\n', encoding="utf-8")
            os.chmod(eacces_path, 0o000)
            try:
                eacces_res = lab_gates.evaluate_soak_gate(
                    eacces_dir, gate_number=3, gate_name="soak_eacces"
                )
                self.assertEqual(eacces_res["status"], "FAIL")
                self.assertIn("cannot open", eacces_res["reason"])
            finally:
                os.chmod(eacces_path, 0o600)

    def test_shared_soak_gate_opt_in_rss_and_restart_guardrails(self) -> None:
        out_dir = Path(self.tmpdir) / "soak_strict"
        out_dir.mkdir()

        # Default behavior remains backward-compatible for 0.0 MB RSS and omitted restarts
        runtime.write_json_atomic(
            out_dir / "latest_soak.json",
            {
                "status": "PASS",
                "duration_nominal_sec": 1200.0,
                "elapsed_sec": 1.0,
                "peak_total_rss_mb": 0.0,
                "new_oom_events": [],
            },
        )
        compat = lab_gates.evaluate_soak_gate(
            out_dir, gate_number=3, gate_name="compat_soak"
        )
        self.assertEqual(compat["status"], "PASS")
        self.assertNotIn("production_restarts", compat)

        # Opt-in require_positive_rss rejects 0.0, missing, and non-numeric RSS
        for bad_rss in (0.0, -5.0, None, "180.0", True):
            payload: Dict[str, Any] = {
                "status": "PASS",
                "elapsed_sec": 1205.0,
                "new_oom_events": [],
                "production_restarts": 0,
            }
            if bad_rss is not None:
                payload["peak_total_rss_mb"] = bad_rss
            runtime.write_json_atomic(out_dir / "latest_soak.json", payload)
            res = lab_gates.evaluate_soak_gate(
                out_dir,
                gate_number=3,
                gate_name="strict_rss",
                use_nominal_duration=False,
                require_positive_rss=True,
            )
            self.assertEqual(res["status"], "FAIL", f"expected FAIL for rss={bad_rss!r}")

        # Opt-in max_production_restarts catches contradictory fields and passes valid 0
        runtime.write_json_atomic(
            out_dir / "latest_soak.json",
            {
                "status": "PASS",
                "elapsed_sec": 1205.0,
                "peak_total_rss_mb": 140.0,
                "new_oom_events": [],
                "production_restarts": 0,
                "restarted_processes": ["rf_collector.py"],
            },
        )
        contradictory = lab_gates.evaluate_soak_gate(
            out_dir,
            gate_number=3,
            gate_name="strict_restarts",
            use_nominal_duration=False,
            require_positive_rss=True,
            max_production_restarts=0,
        )
        self.assertEqual(contradictory["status"], "FAIL")
        self.assertEqual(contradictory["production_restarts"], 1)

        runtime.write_json_atomic(
            out_dir / "latest_soak.json",
            {
                "status": "PASS",
                "elapsed_sec": 1205.0,
                "peak_total_rss_mb": 140.0,
                "new_oom_events": [],
                "production_restarts": {
                    "deck_server.py": 0,
                    "rf_collector.py": 0,
                    "lte_watch.py": 0,
                },
            },
        )
        strict_pass = lab_gates.evaluate_soak_gate(
            out_dir,
            gate_number=3,
            gate_name="strict_restarts",
            use_nominal_duration=False,
            require_positive_rss=True,
            max_production_restarts=0,
        )
        self.assertEqual(strict_pass["status"], "PASS")
        self.assertEqual(strict_pass["production_restarts"], 0)

    def test_shared_strict_numeric_and_boolean_validators(self) -> None:
        for exported in (
            "as_finite_number",
            "as_strict_int",
            "as_non_negative_int",
            "as_positive_int",
            "is_strict_true",
            "is_strict_false",
        ):
            self.assertIn(exported, lab_gates.__all__)

        # as_finite_number
        self.assertEqual(lab_gates.as_finite_number(0), 0.0)
        self.assertEqual(lab_gates.as_finite_number(-12.5), -12.5)
        self.assertEqual(lab_gates.as_finite_number(48000), 48000.0)
        for bad in (
            True,
            False,
            None,
            "12.5",
            "false",
            float("nan"),
            float("inf"),
            float("-inf"),
            10**400,
            [],
            {},
        ):
            self.assertIsNone(
                lab_gates.as_finite_number(bad),
                f"as_finite_number should reject {bad!r}",
            )

        # as_strict_int
        self.assertEqual(lab_gates.as_strict_int(0), 0)
        self.assertEqual(lab_gates.as_strict_int(-15), -15)
        self.assertEqual(lab_gates.as_strict_int(48000), 48000)
        self.assertEqual(lab_gates.as_strict_int(48000.0), 48000)
        self.assertEqual(lab_gates.as_strict_int(-15.0), -15)
        for bad in (
            True,
            False,
            None,
            "48000",
            "0",
            48000.5,
            -0.5,
            float("nan"),
            float("inf"),
            float("-inf"),
            [],
        ):
            self.assertIsNone(
                lab_gates.as_strict_int(bad),
                f"as_strict_int should reject {bad!r}",
            )

        # as_non_negative_int
        self.assertEqual(lab_gates.as_non_negative_int(0), 0)
        self.assertEqual(lab_gates.as_non_negative_int(0.0), 0)
        self.assertEqual(lab_gates.as_non_negative_int(48000.0), 48000)
        for bad in (-1, -1.0, True, False, 1.5, float("inf"), float("nan"), "0", None):
            self.assertIsNone(
                lab_gates.as_non_negative_int(bad),
                f"as_non_negative_int should reject {bad!r}",
            )

        # as_positive_int
        self.assertEqual(lab_gates.as_positive_int(1), 1)
        self.assertEqual(lab_gates.as_positive_int(48000.0), 48000)
        for bad in (0, 0.0, -1, -15, True, False, 1.5, float("inf"), float("nan"), "1", None):
            self.assertIsNone(
                lab_gates.as_positive_int(bad),
                f"as_positive_int should reject {bad!r}",
            )

        # Strict boolean identity helpers
        self.assertTrue(lab_gates.is_strict_true(True))
        for non_true in (False, 1, 0, "true", "false", [True], None):
            self.assertFalse(
                lab_gates.is_strict_true(non_true),
                f"is_strict_true should reject {non_true!r}",
            )
        self.assertTrue(lab_gates.is_strict_false(False))
        for non_false in (True, 0, "", None, []):
            self.assertFalse(
                lab_gates.is_strict_false(non_false),
                f"is_strict_false should reject {non_false!r}",
            )

    def test_shared_safe_file_readers_and_streaming_opener(self) -> None:
        for sym in (
            "FILE_READ_OK",
            "FILE_READ_MISSING",
            "FILE_READ_UNSAFE_PATH",
            "FILE_READ_ERROR",
            "FileReadBytesResult",
            "FileReadTextResult",
            "UnsafeFilePathError",
            "read_regular_file_bytes_with_status",
            "read_regular_file_text_with_status",
            "open_regular_file_stream",
        ):
            self.assertIn(sym, runtime.__all__)

        case_dir = Path(self.tmpdir) / "shared_safe_readers"
        case_dir.mkdir()

        reg_file = case_dir / "sample.txt"
        reg_file.write_text("hello-tb-x704v\n", encoding="utf-8")

        # OK bytes & text
        b_res = runtime.read_regular_file_bytes_with_status(reg_file)
        self.assertEqual(b_res.status, runtime.FILE_READ_OK)
        self.assertEqual(b_res.data, b"hello-tb-x704v\n")
        self.assertEqual(b_res.size_bytes, len(b"hello-tb-x704v\n"))
        self.assertIsNone(b_res.reason)

        t_res = runtime.read_regular_file_text_with_status(reg_file)
        self.assertEqual(t_res.status, runtime.FILE_READ_OK)
        self.assertEqual(t_res.text, "hello-tb-x704v\n")
        self.assertEqual(t_res.size_bytes, len(b"hello-tb-x704v\n"))

        # MISSING (ENOENT)
        missing = case_dir / "does_not_exist.txt"
        self.assertEqual(
            runtime.read_regular_file_bytes_with_status(missing).status,
            runtime.FILE_READ_MISSING,
        )
        self.assertEqual(
            runtime.read_regular_file_text_with_status(missing).status,
            runtime.FILE_READ_MISSING,
        )
        with self.assertRaises(FileNotFoundError):
            with runtime.open_regular_file_stream(missing):
                pass

        # UNSAFE_PATH: symlink, broken symlink, FIFO, directory, /dev/null
        sym_file = case_dir / "sym.txt"
        os.symlink(reg_file, sym_file)
        broken_sym = case_dir / "broken.txt"
        os.symlink(case_dir / "absent_target.txt", broken_sym)
        fifo_path = case_dir / "pipe.fifo"
        os.mkfifo(fifo_path)
        sub_dir = case_dir / "subdir"
        sub_dir.mkdir()

        unsafe_paths: list[Path] = [sym_file, broken_sym, fifo_path, sub_dir]
        if os.path.exists("/dev/null"):
            unsafe_paths.append(Path("/dev/null"))

        for unsafe_path in unsafe_paths:
            res_b = runtime.read_regular_file_bytes_with_status(unsafe_path)
            self.assertEqual(
                res_b.status,
                runtime.FILE_READ_UNSAFE_PATH,
                msg=f"Expected UNSAFE_PATH for {unsafe_path}, got {res_b}",
            )
            self.assertIsNone(res_b.data)
            res_t = runtime.read_regular_file_text_with_status(unsafe_path)
            self.assertEqual(res_t.status, runtime.FILE_READ_UNSAFE_PATH)
            self.assertIsNone(res_t.text)
            with self.assertRaises(runtime.UnsafeFilePathError):
                with runtime.open_regular_file_stream(unsafe_path):
                    pass

        # ERROR: strict UTF-8 decoding failure
        bad_utf8 = case_dir / "bad_utf8.txt"
        bad_utf8.write_bytes(b"\xff\xfe\x00not-utf8")
        bad_t = runtime.read_regular_file_text_with_status(bad_utf8)
        self.assertEqual(bad_t.status, runtime.FILE_READ_ERROR)
        self.assertIsNone(bad_t.text)
        self.assertIn("utf-8", (bad_t.reason or "").lower())

        # ERROR: oversized file via fstat and via post-fstat read loop (capped at max_bytes + 1)
        big_file = case_dir / "big.bin"
        big_file.write_bytes(b"A" * 100)
        over_res = runtime.read_regular_file_bytes_with_status(big_file, max_bytes=32)
        self.assertEqual(over_res.status, runtime.FILE_READ_ERROR)
        self.assertIsNone(over_res.data)
        self.assertIn("limit", (over_res.reason or "").lower())

        with self.assertRaises(ValueError):
            with runtime.open_regular_file_stream(big_file, max_bytes=32):
                pass

        real_fstat = os.fstat
        real_read = os.read
        bytes_read_counter = {"total": 0}

        def _fake_small_fstat(fd: int) -> object:
            st = real_fstat(fd)
            return os.stat_result(
                (st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid, 1, st.st_atime, st.st_mtime, st.st_ctime)
            )

        def _counting_read(fd: int, n: int) -> bytes:
            chunk = real_read(fd, n)
            bytes_read_counter["total"] += len(chunk)
            return chunk

        with mock.patch.object(runtime.os, "fstat", side_effect=_fake_small_fstat), mock.patch.object(
            runtime.os, "read", side_effect=_counting_read
        ):
            grown_res = runtime.read_regular_file_bytes_with_status(big_file, max_bytes=32)
        self.assertEqual(grown_res.status, runtime.FILE_READ_ERROR)
        self.assertLessEqual(bytes_read_counter["total"], 33)

        # Invalid max_bytes values fail closed
        for bad_cap in (-1, True, False, 1.5, "10"):
            bad_res = runtime.read_regular_file_bytes_with_status(
                reg_file, max_bytes=bad_cap  # type: ignore[arg-type]
            )
            self.assertEqual(bad_res.status, runtime.FILE_READ_ERROR)

        # Streaming opener yields (stream, fstat) and closes fd on fstat/fdopen error
        with runtime.open_regular_file_stream(reg_file, max_bytes=1024) as (fh, st):
            self.assertEqual(st.st_size, len(b"hello-tb-x704v\n"))
            self.assertEqual(fh.read(), b"hello-tb-x704v\n")
        self.assertTrue(fh.closed)

        opened_fds: list[int] = []
        closed_fds: list[int] = []
        real_open = os.open
        real_close = os.close

        def _track_open(path_arg, flags, *args, **kwargs):
            fd = real_open(path_arg, flags, *args, **kwargs)
            opened_fds.append(fd)
            return fd

        def _track_close(fd):
            closed_fds.append(fd)
            return real_close(fd)

        with mock.patch.object(runtime.os, "open", side_effect=_track_open), mock.patch.object(
            runtime.os, "close", side_effect=_track_close
        ), mock.patch.object(
            runtime.os, "fdopen", side_effect=OSError(errno.EMFILE, "fdopen fail")
        ):
            with self.assertRaises(OSError):
                with runtime.open_regular_file_stream(reg_file):
                    pass
        self.assertEqual(len(opened_fds), 1)
        self.assertEqual(closed_fds, opened_fds)

    def test_json_and_jsonl_loaders_reject_invalid_utf8_and_nonfinite_constants(
        self,
    ) -> None:
        case_dir = Path(self.tmpdir) / "strict_json_loaders"
        case_dir.mkdir()

        # 1. Invalid UTF-8 bytes in JSON are rejected strictly (no U+FFFD replacement)
        bad_utf8_json = case_dir / "bad_utf8.json"
        bad_utf8_json.write_bytes(b'{"room": "kit\xff\xfechen"}\n')
        utf8_res = runtime.load_json_with_status(bad_utf8_json)
        self.assertEqual(utf8_res.status, runtime.JSON_LOAD_ERROR)
        self.assertIsNone(utf8_res.data)
        self.assertIn("utf-8", (utf8_res.reason or "").lower())
        self.assertIsNone(runtime.load_json_opt(bad_utf8_json))

        # 2. Non-standard JSON constants (NaN, Infinity, -Infinity) are rejected
        for label, literal in (
            ("nan", "NaN"),
            ("pos_inf", "Infinity"),
            ("neg_inf", "-Infinity"),
        ):
            with self.subTest(constant=label):
                bad_const_json = case_dir / f"bad_{label}.json"
                bad_const_json.write_text(
                    f'{{"metric": {literal}}}\n', encoding="utf-8"
                )
                const_res = runtime.load_json_with_status(bad_const_json)
                self.assertEqual(const_res.status, runtime.JSON_LOAD_ERROR)
                self.assertIsNone(const_res.data)
                self.assertIn("invalid json", (const_res.reason or "").lower())
                self.assertIn(literal, const_res.reason or "")
                self.assertIsNone(runtime.load_json_opt(bad_const_json))

        # 3. Valid UTF-8 JSON object continues to load normally
        valid_json = case_dir / "valid_utf8.json"
        valid_json.write_text('{"room": "caf\\u00e9", "rssi": -61.5}\n', encoding="utf-8")
        ok_res = runtime.load_json_with_status(valid_json)
        self.assertEqual(ok_res.status, runtime.JSON_LOAD_OK)
        self.assertEqual(ok_res.data, {"room": "café", "rssi": -61.5})
        self.assertEqual(runtime.load_json_opt(valid_json), {"room": "café", "rssi": -61.5})

        # 4. JSONL: invalid UTF-8 line is skipped with skip_invalid=True, raised with False
        utf8_jsonl = case_dir / "bad_utf8.jsonl"
        utf8_jsonl.write_bytes(
            b'{"seq": 1}\n{"room": "bad\xff\xfe"}\n{"seq": 2}\n'
        )
        self.assertEqual(
            runtime.load_jsonl(utf8_jsonl, skip_invalid=True),
            [{"seq": 1}, {"seq": 2}],
        )
        with self.assertRaises(UnicodeDecodeError):
            runtime.load_jsonl(utf8_jsonl, skip_invalid=False)

        # 5. JSONL: truncated multi-byte UTF-8 tail line with CRLF siblings
        truncated_tail_jsonl = case_dir / "truncated_tail.jsonl"
        truncated_tail_jsonl.write_bytes(
            b'{"seq": 1}\r\n{"seq": 2}\r\n{"tail": "\xe2\x82'
        )
        self.assertEqual(
            runtime.load_jsonl(truncated_tail_jsonl, skip_invalid=True),
            [{"seq": 1}, {"seq": 2}],
        )
        with self.assertRaises(UnicodeDecodeError):
            runtime.load_jsonl(truncated_tail_jsonl, skip_invalid=False)

        # 6. JSONL: NaN / Infinity / -Infinity lines skipped when skip_invalid=True, raised when False
        for label, literal in (
            ("nan", "NaN"),
            ("pos_inf", "Infinity"),
            ("neg_inf", "-Infinity"),
        ):
            with self.subTest(jsonl_constant=label):
                const_jsonl = case_dir / f"const_{label}.jsonl"
                const_jsonl.write_text(
                    f'{{"seq": 1}}\n{{"seq": 2, "val": {literal}}}\n{{"seq": 3}}\n',
                    encoding="utf-8",
                )
                self.assertEqual(
                    runtime.load_jsonl(const_jsonl, skip_invalid=True),
                    [{"seq": 1}, {"seq": 3}],
                )
                with self.assertRaises(ValueError):
                    runtime.load_jsonl(const_jsonl, skip_invalid=False)


class TestDaemonLifecycleGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="lab_lifecycle_guard_test_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _assert_lock_released(self, lock_path: str, msg: str = "") -> None:
        probe = runtime.LabInstanceLock(lock_path)
        res = probe.try_acquire()
        try:
            self.assertTrue(res.acquired, msg or f"lock remained held: {lock_path}")
        finally:
            probe.release()

    def test_exported_in_all_and_contended_standby_output(self) -> None:
        self.assertIn("DaemonLifecycleGuard", runtime.__all__)
        lock_path = os.path.join(self.tmpdir, "contended.lock")
        holder = runtime.LabInstanceLock(lock_path)
        self.assertTrue(holder.try_acquire().acquired)
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                with runtime.DaemonLifecycleGuard(
                    lock_path, service_name="demo_daemon"
                ) as guard:
                    self.assertFalse(guard.acquired)
                    self.assertIsNotNone(guard.lock_result)
                    assert guard.lock_result is not None
                    self.assertEqual(guard.lock_result.status, "STANDBY")
                    self.assertEqual(
                        guard.lock_result.reason, runtime.STANDBY_LOCK_CONTENDED
                    )
                    with self.assertRaises(RuntimeError):
                        guard.install_signals(lambda _s, _f: None)
            out = buf.getvalue().strip()
            self.assertEqual(
                out,
                f"[demo_daemon] status=STANDBY reason={runtime.STANDBY_LOCK_CONTENDED} "
                f"lock={lock_path} owner_pid={os.getpid()}",
            )
            # Holder must still own the lock after contended guard exits.
            probe = runtime.LabInstanceLock(lock_path)
            self.assertFalse(probe.try_acquire().acquired)
        finally:
            holder.release()

    def test_non_main_thread_failure_releases_lock_in_both_modes(self) -> None:
        for pass_in_init in (False, True):
            with self.subTest(pass_in_init=pass_in_init):
                lock_path = os.path.join(
                    self.tmpdir, f"non_main_{int(pass_in_init)}.lock"
                )
                errors: list[BaseException] = []

                def _worker() -> None:
                    try:
                        if pass_in_init:
                            with runtime.DaemonLifecycleGuard(
                                lock_path,
                                service_name="thread_daemon",
                                signal_handler=lambda _s, _f: None,
                            ):
                                pass
                        else:
                            with runtime.DaemonLifecycleGuard(
                                lock_path, service_name="thread_daemon"
                            ) as guard:
                                self.assertTrue(guard.acquired)
                                guard.install_signals(lambda _s, _f: None)
                    except BaseException as exc:
                        errors.append(exc)

                t = threading.Thread(target=_worker)
                t.start()
                t.join(timeout=5.0)
                self.assertFalse(t.is_alive())
                self.assertEqual(len(errors), 1)
                self.assertIsInstance(errors[0], ValueError)
                self._assert_lock_released(lock_path, "lock leaked in worker thread")

    def test_partial_sigterm_failure_restores_sigint_only_and_releases_lock(self) -> None:
        lock_path = os.path.join(self.tmpdir, "partial_sigterm.lock")
        orig_sigint = signal.getsignal(signal.SIGINT)
        orig_sigterm = signal.getsignal(signal.SIGTERM)
        real_signal = signal.signal
        calls: list[tuple[int, Any]] = []

        def _fail_sigterm(sig: int, handler: Any) -> Any:
            calls.append((sig, handler))
            if sig == signal.SIGTERM:
                raise OSError("simulated SIGTERM install failure")
            return real_signal(sig, handler)

        with mock.patch.object(runtime.signal, "signal", side_effect=_fail_sigterm):
            with self.assertRaisesRegex(OSError, "simulated SIGTERM install failure"):
                with runtime.DaemonLifecycleGuard(lock_path) as guard:
                    self.assertTrue(guard.acquired)
                    guard.install_signals(lambda _s, _f: None)

        # SIGINT installed, SIGTERM failed, then ONLY SIGINT restored.
        self.assertEqual([c[0] for c in calls], [signal.SIGINT, signal.SIGTERM, signal.SIGINT])
        self.assertEqual(signal.getsignal(signal.SIGINT), orig_sigint)
        self.assertEqual(signal.getsignal(signal.SIGTERM), orig_sigterm)
        self._assert_lock_released(lock_path)

    def test_none_previous_sigint_handler_skips_none_restores_sigterm_and_releases_lock(
        self,
    ) -> None:
        lock_path = os.path.join(self.tmpdir, "none_prev_sigint.lock")
        orig_sigint = signal.getsignal(signal.SIGINT)
        orig_sigterm = signal.getsignal(signal.SIGTERM)
        real_getsignal = signal.getsignal
        real_signal = signal.signal
        restored: list[tuple[int, Any]] = []

        def _fake_getsignal(sig: int) -> Any:
            if sig == signal.SIGINT:
                return None
            return real_getsignal(sig)

        def _spy_signal(sig: int, handler: Any) -> Any:
            if handler in (orig_sigint, orig_sigterm, None):
                restored.append((sig, handler))
            return real_signal(sig, handler)

        try:
            with (
                mock.patch.object(runtime.signal, "getsignal", side_effect=_fake_getsignal),
                mock.patch.object(runtime.signal, "signal", side_effect=_spy_signal),
            ):
                with runtime.DaemonLifecycleGuard(lock_path) as guard:
                    self.assertTrue(guard.acquired)
                    guard.install_signals(lambda _s, _f: None)
        finally:
            real_signal(signal.SIGINT, orig_sigint)
            real_signal(signal.SIGTERM, orig_sigterm)

        self.assertEqual(restored, [(signal.SIGTERM, orig_sigterm)])
        self.assertEqual(signal.getsignal(signal.SIGTERM), orig_sigterm)
        self._assert_lock_released(lock_path)

    def test_constructor_failure_and_signal_restore_errors_reverse_order(self) -> None:
        lock_path = os.path.join(self.tmpdir, "ctor_fail.lock")
        orig_sigint = signal.getsignal(signal.SIGINT)
        orig_sigterm = signal.getsignal(signal.SIGTERM)

        with self.subTest(case="startup_failure_before_install_signals"):
            with self.assertRaisesRegex(RuntimeError, "writer init boom"):
                with runtime.DaemonLifecycleGuard(lock_path) as guard:
                    self.assertTrue(guard.acquired)
                    raise RuntimeError("writer init boom")
            self._assert_lock_released(lock_path)

        with self.subTest(case="restore_error_without_primary_error_reraises"):
            real_signal = signal.signal
            restore_order: list[int] = []

            def _flaky_restore(sig: int, handler: Any) -> Any:
                if handler in (orig_sigint, orig_sigterm):
                    restore_order.append(sig)
                    real_signal(sig, handler)
                    if sig == signal.SIGTERM:
                        raise OSError("sigterm restore boom")
                    return orig_sigint
                return real_signal(sig, handler)

            with mock.patch.object(runtime.signal, "signal", side_effect=_flaky_restore):
                with self.assertRaisesRegex(OSError, "sigterm restore boom"):
                    with runtime.DaemonLifecycleGuard(lock_path) as guard:
                        guard.install_signals(lambda _s, _f: None)

            self.assertEqual(restore_order, [signal.SIGTERM, signal.SIGINT])
            self.assertEqual(signal.getsignal(signal.SIGINT), orig_sigint)
            self.assertEqual(signal.getsignal(signal.SIGTERM), orig_sigterm)
            self._assert_lock_released(lock_path)

        with self.subTest(case="restore_error_with_primary_error_preserves_primary"):
            real_signal = signal.signal
            restore_order = []

            def _flaky_restore_primary(sig: int, handler: Any) -> Any:
                if handler in (orig_sigint, orig_sigterm):
                    restore_order.append(sig)
                    real_signal(sig, handler)
                    if sig == signal.SIGTERM:
                        raise OSError("secondary restore boom")
                    return orig_sigint
                return real_signal(sig, handler)

            with mock.patch.object(
                runtime.signal, "signal", side_effect=_flaky_restore_primary
            ):
                with self.assertRaisesRegex(RuntimeError, "primary body boom"):
                    with runtime.DaemonLifecycleGuard(lock_path) as guard:
                        guard.install_signals(lambda _s, _f: None)
                        raise RuntimeError("primary body boom")

            self.assertEqual(restore_order, [signal.SIGTERM, signal.SIGINT])
            self.assertEqual(signal.getsignal(signal.SIGINT), orig_sigint)
            self.assertEqual(signal.getsignal(signal.SIGTERM), orig_sigterm)
            self._assert_lock_released(lock_path)

    def test_all_four_daemons_release_lock_and_restore_signals_across_four_fault_scenarios(
        self,
    ) -> None:
        orig_sigint = signal.getsignal(signal.SIGINT)
        orig_sigterm = signal.getsignal(signal.SIGTERM)
        real_signal = signal.signal
        real_getsignal = signal.getsignal

        def _invoke_daemon(name: str, case_dir: str, lock_path: str, ctor_fail: bool) -> None:
            if name == "wifi_motion_lab":
                argv = [
                    "--sock",
                    os.path.join(case_dir, "missing.sock"),
                    "--proc-wireless",
                    os.path.join(case_dir, "missing_wireless"),
                    "--state-file",
                    os.path.join(case_dir, "motion_state.json"),
                    "--events-file",
                    os.path.join(case_dir, "motion_events.jsonl"),
                    "--lockfile",
                    lock_path,
                    "--max-samples",
                    "1",
                    "--poll-hz",
                    "20",
                ]
                if ctor_fail:
                    with mock.patch.object(
                        wifi_motion_lab,
                        "RotatingJsonlWriter",
                        side_effect=RuntimeError("simulated motion writer failure"),
                    ):
                        wifi_motion_lab.main(argv)
                else:
                    with mock.patch.object(
                        wifi_motion_lab.WifiMotionLabDaemon, "run", return_value=None
                    ):
                        wifi_motion_lab.main(argv)
            elif name == "rf_room_map":
                argv = [
                    "--motion-events",
                    os.path.join(case_dir, "motion_events.jsonl"),
                    "--motion-state",
                    os.path.join(case_dir, "motion_state.json"),
                    "--phy-db",
                    os.path.join(case_dir, "phy.db"),
                    "--phy-jsonl",
                    os.path.join(case_dir, "phy.jsonl"),
                    "--lte-dir",
                    os.path.join(case_dir, "lte"),
                    "--lte-state",
                    os.path.join(case_dir, "lte_state.json"),
                    "--rtl-dir",
                    os.path.join(case_dir, "rtl"),
                    "--sensor-state",
                    os.path.join(case_dir, "sensor_state.json"),
                    "--sensor-jsonl",
                    os.path.join(case_dir, "sensor.jsonl"),
                    "--baseline-file",
                    os.path.join(case_dir, "baseline.json"),
                    "--state-file",
                    os.path.join(case_dir, "room_state.json"),
                    "--events-file",
                    os.path.join(case_dir, "room_events.jsonl"),
                    "--lockfile",
                    lock_path,
                    "--once",
                ]
                if ctor_fail:
                    with mock.patch.object(
                        rf_room_map,
                        "RotatingJsonlWriter",
                        side_effect=RuntimeError("simulated rf_room_map writer failure"),
                    ):
                        rf_room_map.main(argv)
                else:
                    with mock.patch.object(
                        rf_room_map.RfRoomMapDaemon,
                        "step",
                        return_value={
                            "status": "STANDBY",
                            "occupancy_zone": "EMPTY",
                            "confidence": 0.0,
                            "active_sectors": [],
                        },
                    ):
                        rf_room_map.main(argv)
            elif name == "lte_phy_tap":
                argv = [
                    "--host",
                    "192.0.2.1" if ctor_fail else "127.0.0.1",
                    "--port",
                    "10000",
                    "--out-dir",
                    os.path.join(case_dir, "lte_out"),
                    "--state-file",
                    os.path.join(case_dir, "lte_state.json"),
                    "--lockfile",
                    lock_path,
                ]
                if ctor_fail:
                    lte_phy_tap.main(argv)
                else:
                    with mock.patch.object(
                        lte_phy_tap.LtePhyTapWorker, "run", return_value=None
                    ):
                        lte_phy_tap.main(argv)
            elif name == "wifi_phy_probe":
                argv = [
                    "--sock",
                    os.path.join(case_dir, "missing_phy.sock"),
                    "--db",
                    os.path.join(case_dir, "phy.db"),
                    "--jsonl",
                    os.path.join(case_dir, "phy.jsonl"),
                    "--lockfile",
                    lock_path,
                    "--once",
                ]
                if ctor_fail:
                    with mock.patch.object(
                        wifi_phy_probe,
                        "RotatingJsonlWriter",
                        side_effect=RuntimeError("simulated phy writer failure"),
                    ):
                        wifi_phy_probe.main(argv)
                else:
                    with mock.patch.object(
                        wifi_phy_probe,
                        "probe_once",
                        return_value={
                            "ts": time.time(),
                            "status": "STANDBY",
                            "bss_count": 0,
                            "signal_poll": {"rssi": None, "noise": None},
                            "latency_ms": 0.1,
                        },
                    ), mock.patch.object(wifi_phy_probe, "prune_lab_db"):
                        wifi_phy_probe.main(argv)
            else:
                raise AssertionError(f"unknown daemon {name}")

        daemons = ("wifi_motion_lab", "rf_room_map", "lte_phy_tap", "wifi_phy_probe")
        scenarios = (
            "constructor_failure",
            "non_main_thread",
            "partial_sigterm_failure",
            "none_prev_sigint",
        )

        for daemon_name in daemons:
            for scenario in scenarios:
                with self.subTest(daemon=daemon_name, scenario=scenario):
                    case_dir = os.path.join(self.tmpdir, f"{daemon_name}_{scenario}")
                    os.makedirs(case_dir, exist_ok=True)
                    lock_path = os.path.join(case_dir, f"{daemon_name}.lock")

                    if scenario == "constructor_failure":
                        with contextlib.redirect_stdout(io.StringIO()):
                            with self.assertRaises((RuntimeError, ValueError)):
                                _invoke_daemon(daemon_name, case_dir, lock_path, ctor_fail=True)
                    elif scenario == "non_main_thread":
                        thread_errs: list[BaseException] = []

                        def _run_in_thread() -> None:
                            try:
                                with contextlib.redirect_stdout(io.StringIO()):
                                    _invoke_daemon(
                                        daemon_name, case_dir, lock_path, ctor_fail=False
                                    )
                            except BaseException as exc:
                                thread_errs.append(exc)

                        t = threading.Thread(target=_run_in_thread)
                        t.start()
                        t.join(timeout=5.0)
                        self.assertFalse(t.is_alive())
                        self.assertEqual(len(thread_errs), 1)
                        self.assertIsInstance(thread_errs[0], ValueError)
                    elif scenario == "partial_sigterm_failure":
                        def _fail_sigterm(sig: int, handler: Any) -> Any:
                            if sig == signal.SIGTERM:
                                raise OSError("simulated SIGTERM registration failure")
                            return real_signal(sig, handler)

                        with (
                            mock.patch.object(
                                runtime.signal, "signal", side_effect=_fail_sigterm
                            ),
                            contextlib.redirect_stdout(io.StringIO()),
                        ):
                            with self.assertRaisesRegex(
                                OSError, "simulated SIGTERM registration failure"
                            ):
                                _invoke_daemon(
                                    daemon_name, case_dir, lock_path, ctor_fail=False
                                )
                    elif scenario == "none_prev_sigint":
                        def _none_sigint(sig: int) -> Any:
                            if sig == signal.SIGINT:
                                return None
                            return real_getsignal(sig)

                        try:
                            with (
                                mock.patch.object(
                                    runtime.signal, "getsignal", side_effect=_none_sigint
                                ),
                                contextlib.redirect_stdout(io.StringIO()),
                            ):
                                _invoke_daemon(
                                    daemon_name, case_dir, lock_path, ctor_fail=False
                                )
                        finally:
                            real_signal(signal.SIGINT, orig_sigint)
                            real_signal(signal.SIGTERM, orig_sigterm)

                    self._assert_lock_released(
                        lock_path,
                        f"{daemon_name} leaked lock in scenario={scenario}",
                    )
                    self.assertEqual(
                        signal.getsignal(signal.SIGINT),
                        orig_sigint,
                        f"{daemon_name} leaked SIGINT in scenario={scenario}",
                    )
                    self.assertEqual(
                        signal.getsignal(signal.SIGTERM),
                        orig_sigterm,
                        f"{daemon_name} leaked SIGTERM in scenario={scenario}",
                    )


class TestLabStructuralDriftGuard(unittest.TestCase):
    def test_no_raw_flock_or_unbounded_jsonl_appenders_outside_runtime(self) -> None:
        lab_root = REPO_ROOT / "deck" / "lab"
        violations: list[str] = []
        for py_file in sorted(lab_root.rglob("*.py")):
            rel_path = py_file.relative_to(REPO_ROOT).as_posix()
            if rel_path == "deck/lab/runtime.py":
                continue
            source = py_file.read_text(encoding="utf-8")
            violations.extend(find_lab_drift_violations(source, rel_path))
        self.assertEqual(
            violations,
            [],
            "Found lab runtime drift violations:\n" + "\n".join(violations),
        )

    def test_ast_guard_catches_synthetic_flock_and_unbounded_jsonl(self) -> None:
        raw_flock_src = (
            "import fcntl\n"
            "def lock_it(fd):\n"
            "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        )
        flock_violations = find_lab_drift_violations(
            raw_flock_src, "deck/lab/synthetic_flock.py"
        )
        self.assertEqual(len(flock_violations), 1)
        self.assertIn("flock()", flock_violations[0])

        unbounded_jsonl_src = (
            "import json\n"
            "def append_jsonl(path, rec):\n"
            "    with open(path, 'a', encoding='utf-8') as fh:\n"
            "        fh.write(json.dumps(rec) + '\\n')\n"
        )
        jsonl_violations = find_lab_drift_violations(
            unbounded_jsonl_src, "deck/lab/synthetic_jsonl.py"
        )
        self.assertEqual(len(jsonl_violations), 1)
        self.assertIn("unbounded open", jsonl_violations[0])


if __name__ == "__main__":
    unittest.main()
