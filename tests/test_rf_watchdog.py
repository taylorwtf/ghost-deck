import ast
import errno
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import rf_watchdog


def _init_rf_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE wifi (bssid TEXT, ssid TEXT, mhz INT, rssi INT, cipher TEXT, last REAL)"
    )
    conn.execute("CREATE TABLE watch (key TEXT)")
    conn.execute(
        "CREATE TABLE events (ts REAL, src TEXT, kind TEXT, data TEXT)"
    )
    conn.commit()
    conn.close()


class TestAtomicWriteJson(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

    def test_call_order_flush_fsync_replace_dir_fsync(self):
        target = os.path.join(self.tmpdir.name, "state.json")
        events = []
        active_file_fds = set()
        active_dir_fds = set()

        orig_ntf = tempfile.NamedTemporaryFile
        orig_fsync = os.fsync
        orig_replace = os.replace
        orig_open = os.open
        orig_close = os.close

        class RecordingFileWrapper:
            def __init__(self, inner):
                self._inner = inner
                self._fd = None

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def flush(self):
                events.append("flush")
                return self._inner.flush()

            def __enter__(self):
                self._inner.__enter__()
                self._fd = self._inner.fileno()
                active_file_fds.add(self._fd)
                return self

            def __exit__(self, exc_type, exc, tb):
                try:
                    return self._inner.__exit__(exc_type, exc, tb)
                finally:
                    active_file_fds.discard(self._fd)

        def fake_ntf(*args, **kwargs):
            return RecordingFileWrapper(orig_ntf(*args, **kwargs))

        def fake_open(path, flags, *args, **kwargs):
            fd = orig_open(path, flags, *args, **kwargs)
            if os.path.abspath(path) == os.path.abspath(self.tmpdir.name):
                active_dir_fds.add(fd)
            return fd

        def fake_close(fd):
            active_dir_fds.discard(fd)
            return orig_close(fd)

        def fake_fsync(fd):
            if fd in active_file_fds:
                events.append("file_fsync")
            elif fd in active_dir_fds:
                events.append("dir_fsync")
            else:
                events.append("other_fsync")
            return orig_fsync(fd)

        def fake_replace(src, dst):
            events.append("replace")
            return orig_replace(src, dst)

        payload = {"watch": "LIVE", "baseline_bssids": 3}
        with mock.patch("tempfile.NamedTemporaryFile", side_effect=fake_ntf), \
             mock.patch("os.open", side_effect=fake_open), \
             mock.patch("os.close", side_effect=fake_close), \
             mock.patch("os.fsync", side_effect=fake_fsync), \
             mock.patch("os.replace", side_effect=fake_replace):
            rf_watchdog.atomic_write_json(target, payload)

        self.assertEqual(events, ["flush", "file_fsync", "replace", "dir_fsync"])
        with open(target, encoding="utf-8") as f:
            self.assertEqual(json.load(f), payload)
        self.assertEqual(os.listdir(self.tmpdir.name), ["state.json"])

    def test_cleans_up_temp_file_on_write_error(self):
        target = os.path.join(self.tmpdir.name, "state.json")
        # Non-JSON-serializable object triggers TypeError during json.dump
        with self.assertRaises(TypeError):
            rf_watchdog.atomic_write_json(target, {"bad": object()})

        self.assertFalse(os.path.exists(target))
        self.assertEqual(os.listdir(self.tmpdir.name), [])

    def test_cleans_up_temp_file_on_fsync_error(self):
        target = os.path.join(self.tmpdir.name, "state.json")
        with mock.patch("os.fsync", side_effect=OSError(errno.EIO, "disk I/O error")):
            with self.assertRaises(OSError) as ctx:
                rf_watchdog.atomic_write_json(target, {"ok": True})
        self.assertEqual(ctx.exception.errno, errno.EIO)
        self.assertFalse(os.path.exists(target))
        self.assertEqual(os.listdir(self.tmpdir.name), [])

    def test_ignores_einval_on_parent_dir_fsync(self):
        target = os.path.join(self.tmpdir.name, "state.json")
        orig_fsync = os.fsync
        calls = {"count": 0}

        def fsync_einval_on_dir(fd):
            calls["count"] += 1
            if calls["count"] == 2:
                raise OSError(errno.EINVAL, "Invalid argument")
            return orig_fsync(fd)

        with mock.patch("os.fsync", side_effect=fsync_einval_on_dir):
            rf_watchdog.atomic_write_json(target, {"k": "v"})

        self.assertEqual(calls["count"], 2)
        with open(target, encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"k": "v"})

    def test_propagates_non_einval_on_parent_dir_fsync(self):
        target = os.path.join(self.tmpdir.name, "state.json")
        orig_fsync = os.fsync
        calls = {"count": 0}

        def fsync_eio_on_dir(fd):
            calls["count"] += 1
            if calls["count"] == 2:
                raise OSError(errno.EIO, "I/O error")
            return orig_fsync(fd)

        with mock.patch("os.fsync", side_effect=fsync_eio_on_dir):
            with self.assertRaises(OSError) as ctx:
                rf_watchdog.atomic_write_json(target, {"k": "v"})

        self.assertEqual(ctx.exception.errno, errno.EIO)


class TestLoadBaseline(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

    def test_missing_baseline_returns_empty_without_stderr(self):
        path = os.path.join(self.tmpdir.name, "watchdog.json")
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            base = rf_watchdog.load_baseline(path)
        self.assertEqual(base, {"bssids": {}, "ssid_bss": {}})
        self.assertEqual(err.getvalue(), "")

    def test_valid_baseline_loads_cleanly(self):
        path = os.path.join(self.tmpdir.name, "watchdog.json")
        expected = {"bssids": {"aa:bb": {"ssid": "net", "first": 1}}, "ssid_bss": {}}
        with open(path, "w", encoding="utf-8") as f:
            json.dump(expected, f)
        base = rf_watchdog.load_baseline(path)
        self.assertEqual(base, expected)

    def test_corrupt_baseline_is_backed_up_and_logged(self):
        path = os.path.join(self.tmpdir.name, "watchdog.json")
        corrupt_text = '{"bssids": {"aa:bb": '
        with open(path, "w", encoding="utf-8") as f:
            f.write(corrupt_text)

        err = io.StringIO()
        with mock.patch("time.time", return_value=1700000123.9), \
             mock.patch("sys.stderr", err):
            base = rf_watchdog.load_baseline(path)

        self.assertEqual(base, {"bssids": {}, "ssid_bss": {}})
        backup = f"{path}.corrupt.1700000123"
        self.assertFalse(os.path.exists(path))
        self.assertTrue(os.path.exists(backup))
        with open(backup, encoding="utf-8") as f:
            self.assertEqual(f.read(), corrupt_text)
        self.assertIn("corrupt baseline", err.getvalue())
        self.assertIn(backup, err.getvalue())

    def test_corrupt_baseline_rename_failure_still_returns_empty(self):
        path = os.path.join(self.tmpdir.name, "watchdog.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("{bad json")

        err = io.StringIO()
        with mock.patch("os.replace", side_effect=OSError(errno.EACCES, "denied")), \
             mock.patch("sys.stderr", err):
            base = rf_watchdog.load_baseline(path)

        self.assertEqual(base, {"bssids": {}, "ssid_bss": {}})
        self.assertIn("failed to move", err.getvalue())


class TestBaselineReset(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.db_path = os.path.join(self.tmpdir.name, "rf.db")
        _init_rf_db(self.db_path)
        self.state_path = os.path.join(self.tmpdir.name, "deck_state.json")
        self.base_path = os.path.join(self.tmpdir.name, "watchdog.json")
        self.out_path = os.path.join(self.tmpdir.name, "watchdog_state.json")
        self.reset_path = os.path.join(self.tmpdir.name, "wd_reset")
        self.lte_path = os.path.join(self.tmpdir.name, "lte_state.json")
        self.mib_path = os.path.join(self.tmpdir.name, "mib_obs.json")
        self.paging_path = os.path.join(self.tmpdir.name, "paging_obs.json")
        rf_watchdog.ALERT_T.clear()

    def _patch_paths(self):
        return mock.patch.multiple(
            rf_watchdog,
            DB=self.db_path,
            STATE=self.state_path,
            BASE=self.base_path,
            OUT=self.out_path,
            RESET=self.reset_path,
            LTE_STATE=self.lte_path,
            MIB_OBS=self.mib_path,
            PAGING_OBS=self.paging_path,
            ha_push=mock.MagicMock(),
        )

    def test_reset_clears_alert_t_and_unlinks_after_base_save(self):
        with open(self.reset_path, "w", encoding="utf-8") as f:
            f.write("1")

        # Populate cooldown map before reset
        self.assertTrue(rf_watchdog.fresh("EVIL_TWIN", "test-key"))
        self.assertFalse(rf_watchdog.fresh("EVIL_TWIN", "test-key"))
        self.assertTrue(len(rf_watchdog.ALERT_T) > 0)

        events = []
        orig_atomic = rf_watchdog.atomic_write_json
        orig_unlink = os.unlink

        def recording_atomic(path, obj):
            if path == self.base_path:
                events.append(("write_base", os.path.exists(self.reset_path)))
            elif path == self.out_path:
                events.append(("write_out", os.path.exists(self.reset_path)))
            return orig_atomic(path, obj)

        def recording_unlink(path):
            if path == self.reset_path:
                events.append(("unlink_reset", os.path.exists(self.base_path)))
            return orig_unlink(path)

        old_base = {"bssids": {"00:11:22:33:44:55": {"ssid": "old", "first": 1}}, "ssid_bss": {}}
        old_alerts = [{"ts": "t", "sev": "HIGH", "rule": "EVIL_TWIN", "data": "old"}]

        with self._patch_paths(), \
             mock.patch.object(rf_watchdog, "atomic_write_json", side_effect=recording_atomic), \
             mock.patch("os.unlink", side_effect=recording_unlink):
            new_base, new_alerts = rf_watchdog.run_cycle(old_base, old_alerts)

        self.assertEqual(rf_watchdog.ALERT_T, {})
        # Fresh alert for same key is now allowed immediately
        self.assertTrue(rf_watchdog.fresh("EVIL_TWIN", "test-key"))
        self.assertFalse(os.path.exists(self.reset_path))
        self.assertEqual(new_base["bssids"], {})
        self.assertEqual(new_base["ssid_bss"], {})
        self.assertEqual(new_alerts[0]["rule"], "BASELINE")

        # Verify wd_reset still existed when BASE was written, and BASE existed when wd_reset was unlinked
        self.assertEqual(
            events,
            [
                ("write_out", True),
                ("write_base", True),
                ("unlink_reset", True),
            ],
        )

    def test_reset_flag_preserved_if_base_save_fails(self):
        with open(self.reset_path, "w", encoding="utf-8") as f:
            f.write("1")

        orig_atomic = rf_watchdog.atomic_write_json

        def fail_on_base(path, obj):
            if path == self.base_path:
                raise OSError(errno.ENOSPC, "No space left on device")
            return orig_atomic(path, obj)

        with self._patch_paths(), \
             mock.patch.object(rf_watchdog, "atomic_write_json", side_effect=fail_on_base):
            with self.assertRaises(OSError):
                rf_watchdog.run_cycle({"bssids": {"aa": {}}, "ssid_bss": {}}, [])

        self.assertTrue(os.path.exists(self.reset_path))

    def test_reset_unlink_ignores_file_not_found(self):
        with open(self.reset_path, "w", encoding="utf-8") as f:
            f.write("1")

        orig_atomic = rf_watchdog.atomic_write_json

        def remove_flag_during_base_write(path, obj):
            orig_atomic(path, obj)
            if path == self.base_path and os.path.exists(self.reset_path):
                os.unlink(self.reset_path)

        with self._patch_paths(), \
             mock.patch.object(
                 rf_watchdog, "atomic_write_json", side_effect=remove_flag_during_base_write
             ):
            new_base, _ = rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [])

        self.assertEqual(new_base["bssids"], {})
        self.assertEqual(new_base["ssid_bss"], {})
        self.assertFalse(os.path.exists(self.reset_path))


class TestNoBareOpenCalls(unittest.TestCase):
    def test_ast_zero_bare_open_calls_in_rf_watchdog(self):
        target_file = os.path.join(DECK_DIR, "rf_watchdog.py")
        with open(target_file, encoding="utf-8") as f:
            tree = ast.parse(f.read(), filename=target_file)

        # Collect all open(...) calls that appear as context expressions in `with` statements
        with_open_calls = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.With):
                for item in node.items:
                    ctx = item.context_expr
                    if (
                        isinstance(ctx, ast.Call)
                        and isinstance(ctx.func, ast.Name)
                        and ctx.func.id == "open"
                    ):
                        with_open_calls.add(id(ctx))

        bare_opens = []
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "open"
                and id(node) not in with_open_calls
            ):
                bare_opens.append(node.lineno)

        self.assertEqual(
            bare_opens,
            [],
            f"Found bare open() calls not wrapped in a `with` statement at lines: {bare_opens}",
        )


if __name__ == "__main__":
    unittest.main()
