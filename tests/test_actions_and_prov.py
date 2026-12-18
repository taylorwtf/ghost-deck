#!/usr/bin/env python3
"""Unit tests for do_action() controls, repeat export safety, and chroot-aware field_prov()."""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _init_test_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS phy (ts REAL, rssi REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS mib (ts REAL, json TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS paging (ts REAL, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS wifi (bssid TEXT PRIMARY KEY, ssid TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS ring_manifest (path TEXT, size INT, sha TEXT, ts REAL)")
    conn.execute("INSERT INTO wifi VALUES ('aa:bb:cc:dd:ee:ff', 'TestNet')")
    conn.execute("INSERT INTO ring_manifest VALUES ('r1.dlf', 123, 'abc', 1.0)")
    conn.execute("INSERT INTO ring_manifest VALUES ('r2.dlf', 456, 'def', 2.0)")
    conn.commit()
    conn.close()


class TestDoActionAndFieldProv(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_actions_")
        self.token = "test-actions-token-0123456789"

        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.sent_dir = os.path.join(self.tmpdir, "edge-core")
        os.makedirs(self.sent_dir, exist_ok=True)

        self.cpu_dir = os.path.join(self.tmpdir, "cpu")
        os.makedirs(self.cpu_dir, exist_ok=True)
        self.cpu0_gov = os.path.join(self.cpu_dir, "cpu0_gov")
        self.cpu1_gov = os.path.join(self.cpu_dir, "cpu1_gov")
        for p in (self.cpu0_gov, self.cpu1_gov):
            with open(p, "w", encoding="utf-8") as fh:
                fh.write("interactive")

        self.bl_max = os.path.join(self.tmpdir, "max_brightness")
        self.bl_cur = os.path.join(self.tmpdir, "brightness")
        with open(self.bl_max, "w", encoding="utf-8") as fh:
            fh.write("255")
        with open(self.bl_cur, "w", encoding="utf-8") as fh:
            fh.write("128")

        self.orig = {
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "RFDB": deck_server.RFDB,
            "SENT": deck_server.SENT,
            "DECK_DIR": deck_server.DECK_DIR,
            "RING_MANIFEST_FALLBACKS": deck_server.RING_MANIFEST_FALLBACKS,
            "CPUFREQ_GOV_GLOB": deck_server.CPUFREQ_GOV_GLOB,
            "BACKLIGHT_MAX": deck_server.BACKLIGHT_MAX,
            "BACKLIGHT_CUR": deck_server.BACKLIGHT_CUR,
            "GUARD_SH": deck_server.GUARD_SH,
        }

        deck_server.AUTH_TOKEN = self.token
        deck_server.RFDB = self.db_path
        deck_server.SENT = self.sent_dir
        deck_server.CPUFREQ_GOV_GLOB = os.path.join(self.cpu_dir, "cpu*_gov")
        deck_server.BACKLIGHT_MAX = self.bl_max
        deck_server.BACKLIGHT_CUR = self.bl_cur
        deck_server.GUARD_SH = os.path.join(self.tmpdir, "guard.sh")

    def tearDown(self):
        for k, v in self.orig.items():
            setattr(deck_server, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_auth_check_preserved(self):
        res = deck_server.do_action({"action": "governor", "value": "performance"}, auth_token="wrong")
        self.assertEqual(res, {"ok": False, "err": "unauthorized"})

    def test_governor_valid_and_invalid(self):
        for gov in ("powersave", "interactive", "performance"):
            res = deck_server.do_action({"action": "governor", "value": gov}, auth_token=self.token)
            self.assertEqual(res, {"ok": True, "gov": gov})
            for p in (self.cpu0_gov, self.cpu1_gov):
                with open(p, encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), gov)

        self.assertEqual(
            deck_server.do_action({"action": "governor"}, auth_token=self.token),
            {"ok": False},
        )
        self.assertEqual(
            deck_server.do_action({"action": "governor", "value": "invalid_gov"}, auth_token=self.token),
            {"ok": False},
        )

    def test_brightness_valid_clamping_and_invalid_inputs(self):
        res = deck_server.do_action({"action": "brightness", "value": 192}, auth_token=self.token)
        self.assertEqual(res, {"ok": True, "v": 192})
        with open(self.bl_cur, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "192")

        # String numeric value
        res = deck_server.do_action({"action": "brightness", "value": "64"}, auth_token=self.token)
        self.assertEqual(res, {"ok": True, "v": 64})

        # Clamp below minimum (10) and above max_brightness (255)
        self.assertEqual(
            deck_server.do_action({"action": "brightness", "value": -50}, auth_token=self.token),
            {"ok": True, "v": 10},
        )
        self.assertEqual(
            deck_server.do_action({"action": "brightness", "value": 999}, auth_token=self.token),
            {"ok": True, "v": 255},
        )

        # Non-numeric / invalid values fall back safely to 128 clamped to [10, mx]
        for bad in (None, "", "abc", True, False, {}, [], float("nan"), float("inf")):
            res = deck_server.do_action({"action": "brightness", "value": bad}, auth_token=self.token)
            self.assertEqual(res, {"ok": True, "v": 128}, f"Failed for input {bad!r}")

    def test_guard_toggle_explicit_and_omitted(self):
        pidf = os.path.join(self.sent_dir, "guard-daemon.pid")
        statef = os.path.join(self.sent_dir, "guard.state")

        # Simulate guard currently ON with pid 4242
        with open(pidf, "w", encoding="utf-8") as fh:
            fh.write("4242")
        with open(statef, "w", encoding="utf-8") as fh:
            fh.write("on 1 now")

        with mock.patch("deck_server.subprocess.run") as mrun:
            # Explicit boolean False turns guard OFF and kills pid
            res = deck_server.do_action({"action": "guard_toggle", "value": False}, auth_token=self.token)
            self.assertEqual(res, {"ok": True, "guard": "off"})
            mrun.assert_called_once_with(["kill", "4242"])
            with open(pidf, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "")
            with open(statef, encoding="utf-8") as fh:
                self.assertTrue(fh.read().startswith("off"))

        with mock.patch("deck_server.subprocess.run") as mrun:
            # Omitted value while OFF toggles guard ON
            res = deck_server.do_action({"action": "guard_toggle"}, auth_token=self.token)
            self.assertEqual(res, {"ok": True, "guard": "on"})
            mrun.assert_called_once_with(["sh", deck_server.GUARD_SH], start_new_session=True)

        # Simulate guard ON again and test omitted value toggling OFF
        with open(pidf, "w", encoding="utf-8") as fh:
            fh.write("5151")
        with open(statef, "w", encoding="utf-8") as fh:
            fh.write("on 1 now")
        with mock.patch("deck_server.subprocess.run") as mrun:
            res = deck_server.do_action({"action": "guard_toggle"}, auth_token=self.token)
            self.assertEqual(res, {"ok": True, "guard": "off"})
            mrun.assert_called_once_with(["kill", "5151"])

        # Explicit boolean True turns guard ON
        with mock.patch("deck_server.subprocess.run") as mrun:
            res = deck_server.do_action({"action": "guard_toggle", "value": True}, auth_token=self.token)
            self.assertEqual(res, {"ok": True, "guard": "on"})
            mrun.assert_called_once_with(["sh", deck_server.GUARD_SH], start_new_session=True)

    def test_repeat_export_succeeds_same_second(self):
        with mock.patch("deck_server.time.strftime", return_value="20261217_2000"):
            res1 = deck_server.do_action({"action": "export"}, auth_token=self.token)
            res2 = deck_server.do_action({"action": "export"}, auth_token=self.token)

        self.assertTrue(res1["ok"])
        self.assertTrue(res2["ok"])
        self.assertEqual(res1["dir"], res2["dir"])
        self.assertGreater(res2["tables"], 0)
        manifest_file = os.path.join(res2["dir"], "manifest.json")
        self.assertTrue(os.path.isfile(manifest_file))
        with open(manifest_file, encoding="utf-8") as fh:
            man = json.load(fh)
        self.assertIn("wifi", man)
        self.assertEqual(man["wifi"][0], 1)

    def test_field_prov_chroot_path_preferred_over_host(self):
        chroot_deck = os.path.join(self.tmpdir, "chroot_deck")
        chroot_lte = os.path.join(chroot_deck, "lte")
        os.makedirs(chroot_lte, exist_ok=True)
        chroot_manifest = os.path.join(chroot_lte, "ring_manifest.txt")
        with open(chroot_manifest, "w", encoding="utf-8") as fh:
            fh.write("a.dlf\nb.dlf\nc.dlf\n")

        host_manifest = os.path.join(self.tmpdir, "host_ring_manifest.txt")
        with open(host_manifest, "w", encoding="utf-8") as fh:
            fh.write("only_one.dlf\n")

        deck_server.DECK_DIR = chroot_deck
        deck_server.RING_MANIFEST_FALLBACKS = (host_manifest,)

        prov = deck_server.field_prov()
        self.assertEqual(prov["ring_manifest_path"], chroot_manifest)
        self.assertEqual(prov["ring_n"], 3)

    def test_field_prov_host_fallback_when_chroot_missing(self):
        empty_deck = os.path.join(self.tmpdir, "empty_deck")
        os.makedirs(empty_deck, exist_ok=True)

        host_manifest = os.path.join(self.tmpdir, "host_ring_manifest.txt")
        with open(host_manifest, "w", encoding="utf-8") as fh:
            fh.write("h1.dlf\nh2.dlf\nh3.dlf\nh4.dlf\n")

        deck_server.DECK_DIR = empty_deck
        deck_server.RING_MANIFEST_FALLBACKS = (
            os.path.join(self.tmpdir, "missing_chroot_manifest.txt"),
            host_manifest,
        )

        prov = deck_server.field_prov()
        self.assertEqual(prov["ring_manifest_path"], host_manifest)
        self.assertEqual(prov["ring_n"], 4)

    def test_field_prov_returns_none_when_no_manifest_exists(self):
        empty_deck = os.path.join(self.tmpdir, "empty_deck_none")
        os.makedirs(empty_deck, exist_ok=True)

        deck_server.DECK_DIR = empty_deck
        deck_server.RING_MANIFEST_FALLBACKS = (
            os.path.join(self.tmpdir, "missing_1.txt"),
            os.path.join(self.tmpdir, "missing_2.txt"),
        )

        prov = deck_server.field_prov()
        self.assertIsNone(prov["ring_manifest_path"])
        # Falls back to sqlite ring_manifest table (2 rows seeded in _init_test_db)
        self.assertEqual(prov["ring_n"], 2)

        # When DB is also unavailable, ring_manifest_path stays None and ring_n is -1
        deck_server.RFDB = os.path.join(self.tmpdir, "nonexistent.db")
        prov_no_db = deck_server.field_prov()
        self.assertIsNone(prov_no_db["ring_manifest_path"])
        self.assertEqual(prov_no_db["ring_n"], -1)


if __name__ == "__main__":
    unittest.main()
