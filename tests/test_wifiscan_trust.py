#!/usr/bin/env python3
"""Offline unit tests for trusted_io.read_wifi_scan() and rf_collector.wifiscan_poll() hardening."""

import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import rf_collector
import trusted_io


def _write_json(path, payload, mode=0o644):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    os.chmod(path, mode)


def _stat_with_uid(st_res, uid, gid=None):
    return os.stat_result(
        (
            st_res.st_mode,
            st_res.st_ino,
            st_res.st_dev,
            st_res.st_nlink,
            uid,
            uid if gid is None else gid,
            st_res.st_size,
            st_res.st_atime,
            st_res.st_mtime,
            st_res.st_ctime,
        )
    )


class TestWifiscanTrust(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="wifiscan_trust_")
        os.chmod(self.tmpdir, 0o755)
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self._orig_db = rf_collector.DB
        self._orig_paths = rf_collector.WIFISCAN_PATHS
        self._orig_root_paths = rf_collector.WIFISCAN_ROOT_PATHS
        rf_collector.DB = self.db_path
        rf_collector.HIST_T.clear()
        rf_collector.WIFISCAN_LAST.clear()
        self.db = rf_collector.db_init()
        self.oui = {"AABBCC": "LabVendor"}
        self.now = 1_750_000_000.0
        self.valid_payload = {
            "ts": self.now,
            "rows": [
                ["LabAP", "aa:bb:cc:dd:ee:ff", -55, 36, 5180, "[WPA2-PSK-CCMP][ESS]"],
            ],
        }

    def tearDown(self):
        self.db.close()
        rf_collector.DB = self._orig_db
        rf_collector.WIFISCAN_PATHS = self._orig_paths
        rf_collector.WIFISCAN_ROOT_PATHS = self._orig_root_paths
        rf_collector.HIST_T.clear()
        rf_collector.WIFISCAN_LAST.clear()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_symlink_file_rejected_and_falls_back_to_wpa_and_dumpsys(self):
        target = os.path.join(self.tmpdir, "real_scan.json")
        symlink = os.path.join(self.tmpdir, "wifi_scan.json")
        _write_json(target, self.valid_payload, mode=0o644)
        os.symlink(target, symlink)

        with self.assertRaises(OSError):
            trusted_io.read_wifi_scan(symlink)

        rf_collector.WIFISCAN_PATHS = (symlink,)
        st_wpa = {}
        wpa_out = (
            "bssid / frequency / signal level / flags / ssid\n"
            "11:22:33:44:55:66\t2437\t-60\t[WPA2-PSK-CCMP][ESS]\tWpaFallbackAP\n"
        )
        with (
            mock.patch.object(rf_collector.time, "time", return_value=self.now + 1.0),
            mock.patch.object(rf_collector, "wpa", return_value=wpa_out),
        ):
            rf_collector.wifi_poll(self.db, self.oui, st_wpa)

        self.assertEqual(st_wpa["wifi"], "LIVE")
        self.assertEqual(st_wpa["wifi_networks"], 1)
        self.assertNotIn("wifi_src", st_wpa)
        self.assertIsNotNone(
            self.db.execute(
                "SELECT 1 FROM wifi WHERE bssid=?", ("11:22:33:44:55:66",)
            ).fetchone()
        )
        self.assertIsNone(
            self.db.execute(
                "SELECT 1 FROM wifi WHERE bssid=?", ("aa:bb:cc:dd:ee:ff",)
            ).fetchone()
        )

        st_ds = {}
        with (
            mock.patch.object(rf_collector.time, "time", return_value=self.now + 2.0),
            mock.patch.object(rf_collector, "wpa", return_value="ERR No such file"),
            mock.patch.object(
                rf_collector,
                "dumpsys_bss",
                return_value=[("22:33:44:55:66:77", 5180, -58, "DumpsysFallbackAP")],
            ),
        ):
            rf_collector.wifi_poll(self.db, self.oui, st_ds)

        self.assertEqual(st_ds["wifi"], "LIVE")
        self.assertEqual(st_ds["wifi_src"], "dumpsys")
        self.assertEqual(st_ds["wifi_networks"], 1)

    def test_symlink_parent_directory_rejected(self):
        real_dir = os.path.join(self.tmpdir, "real_dir")
        os.mkdir(real_dir, 0o755)
        real_file = os.path.join(real_dir, "wifi_scan.json")
        _write_json(real_file, self.valid_payload, mode=0o644)

        link_dir = os.path.join(self.tmpdir, "link_dir")
        os.symlink(real_dir, link_dir)
        via_link = os.path.join(link_dir, "wifi_scan.json")

        with self.assertRaises(PermissionError):
            trusted_io.read_wifi_scan(via_link)

        rf_collector.WIFISCAN_PATHS = (via_link,)
        with mock.patch.object(rf_collector.time, "time", return_value=self.now + 1.0):
            self.assertFalse(rf_collector.wifiscan_poll(self.db, self.oui, {}))

    def test_fifo_rejected_without_hanging(self):
        fifo_path = os.path.join(self.tmpdir, "wifi_scan.json")
        os.mkfifo(fifo_path, 0o644)

        with self.assertRaises(PermissionError):
            trusted_io.read_wifi_scan(fifo_path)

        rf_collector.WIFISCAN_PATHS = (fifo_path,)
        st = {}
        with (
            mock.patch.object(rf_collector.time, "time", return_value=self.now + 1.0),
            mock.patch.object(rf_collector, "wpa", return_value="ERR No such file"),
            mock.patch.object(
                rf_collector,
                "dumpsys_bss",
                return_value=[("33:44:55:66:77:88", 2412, -64, "AfterFifoAP")],
            ),
        ):
            rf_collector.wifi_poll(self.db, self.oui, st)

        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_src"], "dumpsys")

    def test_oversized_payload_rejected(self):
        huge_path = os.path.join(self.tmpdir, "wifi_scan.json")
        payload = {
            "ts": self.now,
            "rows": [
                ["A" * (trusted_io.DEFAULT_MAX_BYTES + 1024), "aa:bb:cc:dd:ee:ff", -50, 1, 2412, "[ESS]"]
            ],
        }
        _write_json(huge_path, payload, mode=0o644)

        with self.assertRaises(ValueError):
            trusted_io.read_wifi_scan(huge_path)

        rf_collector.WIFISCAN_PATHS = (huge_path,)
        with mock.patch.object(rf_collector.time, "time", return_value=self.now + 1.0):
            self.assertFalse(rf_collector.wifiscan_poll(self.db, self.oui, {}))

    def test_group_and_world_writable_file_and_parent_rejected(self):
        for mode in (0o666, 0o664, 0o620, 0o602):
            path = os.path.join(self.tmpdir, "scan_%o.json" % mode)
            _write_json(path, self.valid_payload, mode=mode)
            with self.assertRaises(PermissionError, msg="Expected reject for mode %o" % mode):
                trusted_io.read_wifi_scan(path)
            rf_collector.WIFISCAN_PATHS = (path,)
            with mock.patch.object(rf_collector.time, "time", return_value=self.now + 1.0):
                self.assertFalse(rf_collector.wifiscan_poll(self.db, self.oui, {}))

        sub = os.path.join(self.tmpdir, "writable_parent")
        os.mkdir(sub, 0o755)
        path = os.path.join(sub, "wifi_scan.json")
        _write_json(path, self.valid_payload, mode=0o644)
        for dmode in (0o770, 0o775, 0o777):
            os.chmod(sub, dmode)
            with self.assertRaises(PermissionError, msg="Expected reject for dir mode %o" % dmode):
                trusted_io.read_wifi_scan(path)
        os.chmod(sub, 0o755)

    def test_app_owned_matching_parent_accepted_and_mismatch_rejected(self):
        app_dir = os.path.join(self.tmpdir, "wifiscan_bind")
        os.mkdir(app_dir, 0o755)
        scan_file = os.path.join(app_dir, "wifi_scan.json")
        _write_json(scan_file, self.valid_payload, mode=0o644)

        real_lstat = os.lstat
        real_fstat = os.fstat

        # Matching non-root app UID (e.g. 10247) succeeds
        with (
            mock.patch("os.lstat", side_effect=lambda p: _stat_with_uid(real_lstat(p), 10247)),
            mock.patch("os.fstat", side_effect=lambda fd: _stat_with_uid(real_fstat(fd), 10247)),
        ):
            ts, rows = trusted_io.read_wifi_scan(scan_file)
            self.assertEqual(ts, self.now)
            self.assertEqual(len(rows), 1)

        # Mismatched file owner (10999 != parent 10247) is rejected
        with (
            mock.patch("os.lstat", side_effect=lambda p: _stat_with_uid(real_lstat(p), 10247)),
            mock.patch("os.fstat", side_effect=lambda fd: _stat_with_uid(real_fstat(fd), 10999)),
        ):
            with self.assertRaises(PermissionError):
                trusted_io.read_wifi_scan(scan_file)

    def test_root_ownership_enforced_on_fallback_path(self):
        fallback_path = os.path.join(self.tmpdir, "wifi_scan_fallback.json")
        _write_json(fallback_path, self.valid_payload, mode=0o644)

        real_lstat = os.lstat
        real_fstat = os.fstat

        rf_collector.WIFISCAN_PATHS = (fallback_path,)
        rf_collector.WIFISCAN_ROOT_PATHS = frozenset((fallback_path,))

        # Non-root owner on root fallback path must be rejected even if file == parent owner
        with (
            mock.patch("os.lstat", side_effect=lambda p: _stat_with_uid(real_lstat(p), 10247)),
            mock.patch("os.fstat", side_effect=lambda fd: _stat_with_uid(real_fstat(fd), 10247)),
            mock.patch.object(rf_collector.time, "time", return_value=self.now + 1.0),
        ):
            self.assertFalse(rf_collector.wifiscan_poll(self.db, self.oui, {}))

        # Root owner (uid 0) on root fallback path is accepted
        st = {}
        with (
            mock.patch("os.lstat", side_effect=lambda p: _stat_with_uid(real_lstat(p), 0)),
            mock.patch("os.fstat", side_effect=lambda fd: _stat_with_uid(real_fstat(fd), 0)),
            mock.patch.object(rf_collector.time, "time", return_value=self.now + 1.0),
        ):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, st))
        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_networks"], 1)

    def test_non_dict_json_root_and_invalid_schema_rejected_without_raising(self):
        bad_payloads = [
            ["not", "a", "dict"],
            "just-a-string",
            12345,
            None,
            {"ts": True, "rows": []},
            {"ts": "1750000000", "rows": []},
            {"ts": self.now, "rows": "not-a-list"},
            {"rows": []},
        ]
        path = os.path.join(self.tmpdir, "wifi_scan.json")
        rf_collector.WIFISCAN_PATHS = (path,)
        for payload in bad_payloads:
            _write_json(path, payload, mode=0o644)
            with self.assertRaises(ValueError, msg="Expected ValueError for %r" % (payload,)):
                trusted_io.read_wifi_scan(path)
            with mock.patch.object(rf_collector.time, "time", return_value=self.now + 1.0):
                self.assertFalse(rf_collector.wifiscan_poll(self.db, self.oui, {}))

        # Non-finite float timestamps (NaN / Inf) rejected
        for raw_json in ('{"ts": NaN, "rows": []}', '{"ts": Infinity, "rows": []}'):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(raw_json)
            os.chmod(path, 0o644)
            with self.assertRaises(ValueError):
                trusted_io.read_wifi_scan(path)
            with mock.patch.object(rf_collector.time, "time", return_value=self.now + 1.0):
                self.assertFalse(rf_collector.wifiscan_poll(self.db, self.oui, {}))


if __name__ == "__main__":
    unittest.main()
