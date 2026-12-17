import gzip
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
LAB_DIR = os.path.join(DECK_DIR, "lab")
AUDIT_DIR = os.path.join(LAB_DIR, "audit")
LEGACY_DIR = os.path.join(LAB_DIR, "legacy")

if LAB_DIR not in sys.path:
    sys.path.insert(0, LAB_DIR)
if AUDIT_DIR not in sys.path:
    sys.path.insert(0, AUDIT_DIR)

import lab_guard  # noqa: E402
import passive_audit  # noqa: E402


def _make_fake_proc(proc_root, daemons_map, diag_holder_pid=None, diag_path="/dev/diag"):
    """Create a fake /proc tree with cmdline and optional fd symlinks."""
    os.makedirs(proc_root, exist_ok=True)
    for daemon_path, pids in daemons_map.items():
        for pid in pids:
            pdir = os.path.join(proc_root, str(pid))
            os.makedirs(os.path.join(pdir, "fd"), exist_ok=True)
            cmdline = f"/usr/bin/python3\x00-u\x00{daemon_path}\x00".encode("utf-8")
            with open(os.path.join(pdir, "cmdline"), "wb") as fh:
                fh.write(cmdline)
            if diag_holder_pid == pid:
                os.symlink(diag_path, os.path.join(pdir, "fd", "3"))


class TestLabDirectoryAndGitignore(unittest.TestCase):
    def test_lab_tree_and_legacy_relocation(self):
        self.assertTrue(os.path.isfile(os.path.join(LAB_DIR, "lab_guard.py")))
        self.assertTrue(os.path.isfile(os.path.join(AUDIT_DIR, "passive_audit.py")))
        self.assertTrue(os.path.isdir(os.path.join(LAB_DIR, "experiments")))
        self.assertTrue(os.path.isdir(os.path.join(LAB_DIR, "legacy")))
        self.assertTrue(os.path.isdir(os.path.join(LAB_DIR, "data")))

        for legacy in ("direct2.py", "ld_test.py", "lte_restart.py", "atdrv.py", "atdrv2.py"):
            self.assertFalse(
                os.path.exists(os.path.join(DECK_DIR, legacy)),
                f"{legacy} must not sit in deck/ root",
            )
            self.assertTrue(
                os.path.isfile(os.path.join(LEGACY_DIR, legacy)),
                f"{legacy} must exist in deck/lab/legacy/",
            )

    def test_lab_data_is_gitignored(self):
        res = subprocess.run(
            ["git", "check-ignore", "deck/lab/data/audit_20261217/raw_wifi.txt"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0)

        keep = subprocess.run(
            ["git", "check-ignore", "deck/lab/data/.gitkeep"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(keep.returncode, 0)


class TestLabGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ghost_lab_test_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_protected_paths_blocked_including_traversal_and_symlinks(self):
        blocked = [
            "/root/deck/rf.db",
            "/root/deck/rf.db-wal",
            "/root/deck/lab/../rf.db",
            "/data/adb/edge-core/lte_state.json",
            "/data/adb/edge-core/decoded_cells.json",
            "/root/deck/lte/ring/cap_1.pcap",
            "/root/deck/lte/usb_ring/usb__1.dlf",
            "/dev/diag",
            "/dev/at_usb0",
            "/sys/module/wlan/parameters/con_mode",
            "/sys/module/prima/parameters/con_mode",
        ]
        for p in blocked:
            self.assertTrue(lab_guard.is_protected_path(p), f"Expected blocked: {p}")
            with self.assertRaises(lab_guard.LabGuardError):
                lab_guard.assert_safe_output_path(p)

        # Symlink pointing to a protected path must also be blocked
        sym = os.path.join(self.tmp, "escape_rf_db")
        os.symlink("/root/deck/rf.db", sym)
        self.assertTrue(lab_guard.is_protected_path(sym))
        with self.assertRaises(lab_guard.LabGuardError):
            lab_guard.assert_safe_output_path(sym)

        # Safe lab path is allowed
        safe_path = os.path.join(self.tmp, "rf_capabilities.json")
        self.assertEqual(lab_guard.assert_safe_output_path(safe_path), os.path.abspath(safe_path))

    def test_daemon_health_comparison_detects_restarts_and_diag_drops(self):
        proc_root = os.path.join(self.tmp, "proc")
        lte_state = os.path.join(self.tmp, "lte_state.json")
        with open(lte_state, "w", encoding="utf-8") as fh:
            json.dump({"bytes": 50000}, fh)

        daemons_before = {d: [1000 + i] for i, d in enumerate(lab_guard.SUPERVISED_DAEMONS)}
        _make_fake_proc(proc_root, daemons_before)
        before = lab_guard.snapshot_health(proc_root=proc_root, lte_state_path=lte_state)

        # Unchanged PIDs and increasing bytes -> OK
        with open(lte_state, "w", encoding="utf-8") as fh:
            json.dump({"bytes": 55000}, fh)
        after_ok = lab_guard.snapshot_health(proc_root=proc_root, lte_state_path=lte_state)
        cmp_ok = lab_guard.compare_health(before, after_ok)
        self.assertTrue(cmp_ok["ok"])
        self.assertTrue(cmp_ok["all_pids_unchanged"])
        self.assertFalse(cmp_ok["diag_bytes_dropped"])

        # Restarted daemon PID -> FAIL
        shutil.rmtree(os.path.join(proc_root, "1002"))
        _make_fake_proc(proc_root, {"/root/deck/lte/lte_watch.py": [2002]})
        after_restart = lab_guard.snapshot_health(proc_root=proc_root, lte_state_path=lte_state)
        cmp_restart = lab_guard.compare_health(before, after_restart)
        self.assertFalse(cmp_restart["ok"])
        self.assertFalse(cmp_restart["all_pids_unchanged"])
        self.assertEqual(len(cmp_restart["restarts_detected"]), 1)

        # DIAG bytes drop -> FAIL
        with open(lte_state, "w", encoding="utf-8") as fh:
            json.dump({"bytes": 1000}, fh)
        after_drop = lab_guard.snapshot_health(proc_root=proc_root, lte_state_path=lte_state)
        cmp_drop = lab_guard.compare_health(before, after_drop)
        self.assertFalse(cmp_drop["ok"])
        self.assertTrue(cmp_drop["diag_bytes_dropped"])

    def test_runtime_guard_blocks_production_writes_and_daemon_kills(self):
        proc_root = os.path.join(self.tmp, "proc")
        data_dir = os.path.join(self.tmp, "lab_data")
        daemons = {d: [40000 + i] for i, d in enumerate(lab_guard.SUPERVISED_DAEMONS)}
        _make_fake_proc(proc_root, daemons)

        # 1. Safe experiment succeeds and writes inside GHOST_LAB_DATA_DIR
        safe_script = os.path.join(self.tmp, "safe_exp.py")
        with open(safe_script, "w", encoding="utf-8") as fh:
            fh.write(
                "import os\n"
                "assert os.environ['GHOST_LAB_MODE'] == '1'\n"
                "out = os.path.join(os.environ['GHOST_LAB_DATA_DIR'], 'ok.txt')\n"
                "with open(out, 'w') as f: f.write('ok')\n"
            )
        rc, health = lab_guard.run_guarded_script(
            safe_script, proc_root=proc_root, lab_data_dir=data_dir
        )
        self.assertEqual(rc, 0)
        self.assertTrue(health["ok"])
        self.assertTrue(os.path.isfile(os.path.join(data_dir, "ok.txt")))

        # 2. Unsafe write to /data/adb/edge-core/lte_state.json is blocked
        bad_write = os.path.join(self.tmp, "bad_write.py")
        with open(bad_write, "w", encoding="utf-8") as fh:
            fh.write("open('/data/adb/edge-core/lte_state.json', 'w').write('{}')\n")
        rc, _ = lab_guard.run_guarded_script(
            bad_write, proc_root=proc_root, lab_data_dir=data_dir
        )
        self.assertNotEqual(rc, 0)

        # 3. Unsafe sqlite3.connect to /root/deck/rf.db is blocked
        bad_db = os.path.join(self.tmp, "bad_db.py")
        with open(bad_db, "w", encoding="utf-8") as fh:
            fh.write("import sqlite3\nsqlite3.connect('/root/deck/rf.db')\n")
        rc, _ = lab_guard.run_guarded_script(
            bad_db, proc_root=proc_root, lab_data_dir=data_dir
        )
        self.assertNotEqual(rc, 0)

        # 4. Unsafe open of /dev/diag (even O_RDONLY) is blocked
        bad_diag = os.path.join(self.tmp, "bad_diag.py")
        with open(bad_diag, "w", encoding="utf-8") as fh:
            fh.write("import os\nos.open('/dev/diag', os.O_RDONLY)\n")
        rc, _ = lab_guard.run_guarded_script(
            bad_diag, proc_root=proc_root, lab_data_dir=data_dir
        )
        self.assertNotEqual(rc, 0)

        # 5. Unsafe os.kill against supervised daemon PID is blocked
        bad_kill = os.path.join(self.tmp, "bad_kill.py")
        with open(bad_kill, "w", encoding="utf-8") as fh:
            fh.write("import os, signal\nos.kill(40002, signal.SIGKILL)\n")
        rc, _ = lab_guard.run_guarded_script(
            bad_kill, proc_root=proc_root, lab_data_dir=data_dir
        )
        self.assertNotEqual(rc, 0)


class TestPassiveAudit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ghost_audit_test_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_passive_audit_with_tbx704v_fixtures(self):
        proc_root = os.path.join(self.tmp, "proc")
        dev_diag = os.path.join(self.tmp, "dev_diag")
        with open(dev_diag, "wb") as fh:
            fh.write(b"")

        daemons = {d: [5000 + i] for i, d in enumerate(lab_guard.SUPERVISED_DAEMONS)}
        _make_fake_proc(
            proc_root,
            daemons,
            diag_holder_pid=5002,  # lte_watch.py
            diag_path=dev_diag,
        )

        # Kernel config.gz matching TB-X704V 3.18.140
        cfg_gz = os.path.join(self.tmp, "config.gz")
        with gzip.open(cfg_gz, "wt", encoding="utf-8") as fh:
            fh.write(
                "CONFIG_DIAG_CHAR=y\n"
                "CONFIG_DIAG_OVER_USB=y\n"
                "CONFIG_BT=y\n"
                "CONFIG_BT_LE=y\n"
                "# CONFIG_IIO is not set\n"
                "CONFIG_QMI_ENCDEC=y\n"
            )

        # con_mode sysfs file (read-only verification)
        con_mode = os.path.join(self.tmp, "con_mode")
        with open(con_mode, "w", encoding="utf-8") as fh:
            fh.write("0\n")
        con_mode_mtime_before = os.path.getmtime(con_mode)

        # Ring dir and lte_state.json
        ring_dir = os.path.join(self.tmp, "ring")
        os.makedirs(ring_dir, exist_ok=True)
        with open(os.path.join(ring_dir, "cap_20261217_000000.pcap"), "wb") as fh:
            fh.write(b"\x00" * 4096)

        lte_state = os.path.join(self.tmp, "lte_state.json")
        with open(lte_state, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "status": "CAPTURE_STANDBY_NO_SIM",
                    "state": "DIAG_SIB_LIVE",
                    "sim": "ABSENT",
                    "diag_open": True,
                    "bytes": 120253,
                    "cells": [{"pci": 208, "earfcn": 2000}],
                },
                fh,
            )

        # GPS HAL linking libloc_stub.so
        gps_hal = os.path.join(self.tmp, "gps.default.so")
        with open(gps_hal, "wb") as fh:
            fh.write(b"\x7fELF...libloc_pla.so...libloc_stub.so...")

        # Empty kernel input devices (no IMU nodes)
        input_devs = os.path.join(self.tmp, "input_devices")
        with open(input_devs, "w", encoding="utf-8") as fh:
            fh.write('N: Name="gpio-keys"\nH: Handlers=kbd event0\n')

        def fake_wpa(_sock, cmd):
            if cmd == "SIGNAL_POLL":
                return True, "RSSI=-58\nLINKSPEED=72\nNOISE=-92\nFREQUENCY=5180\nAVG_RSSI=-59\n"
            if cmd == "STATUS":
                return True, "bssid=aa:bb:cc:dd:ee:ff\nfreq=5180\nssid=LABNET\nwpa_state=COMPLETED\n"
            if cmd == "SCAN_RESULTS":
                return (
                    True,
                    "bssid / frequency / signal level / flags / ssid\n"
                    "aa:bb:cc:dd:ee:ff\t5180\t-58\t[WPA2-PSK-CCMP]\tLABNET\n"
                    "11:22:33:44:55:66\t2437\t-67\t[WPA2-PSK-CCMP]\tLAB24\n",
                )
            return False, "UNKNOWN COMMAND"

        def fake_cmd(cmd, _timeout):
            joined = " ".join(cmd)
            if joined == "getprop ro.product.model":
                return 0, "Lenovo TB-X704V\n", ""
            if joined == "getprop ro.build.version.release":
                return 0, "11\n", ""
            if joined == "getprop ro.build.display.id":
                return 0, "lineage_tbx704-userdebug 11\n", ""
            if joined == "iw list":
                return (
                    0,
                    "Wiphy phy0\n\tSupported interface modes:\n\t\t* managed\n\t\t* AP\n",
                    "",
                )
            if joined == "iw dev":
                return 0, "phy#0\n\tInterface wlan0\n", ""
            if joined == "dumpsys wifirtt":
                return 0, "Can't find service: wifirtt\n", ""
            if joined == "dumpsys bluetooth_manager":
                return 0, "Bluetooth Status\n  enabled: false\n  state: OFF\n", ""
            if joined == "dumpsys location":
                return 0, "Last Known Locations:\nLast Known Locations Coarse Intervals:\n", ""
            if joined == "dumpsys sensorservice":
                return (
                    0,
                    "Sensor List:\n"
                    "BMI160 Accelerometer | android.sensor.accelerometer\n"
                    "BMI160 Gyroscope | android.sensor.gyroscope\n",
                    "",
                )
            return 127, "", f"not found: {cmd[0]}"

        env = passive_audit.AuditEnv(
            proc_root=proc_root,
            proc_config_gz=cfg_gz,
            input_devices_path=input_devs,
            iio_devices_dir=os.path.join(self.tmp, "no_iio"),
            bt_sysfs_dir=os.path.join(self.tmp, "no_bt"),
            con_mode_paths=(con_mode,),
            dev_diag_path=dev_diag,
            lte_state_path=lte_state,
            ring_dirs=(ring_dir,),
            rf_sidecar_path=os.path.join(self.tmp, "no_sidecar.json"),
            gps_hal_candidates=(gps_hal,),
            gnss_node_paths=(os.path.join(self.tmp, "no_gss"),),
            sensor_hal_globs=(),
            run_cmd=fake_cmd,
            wpa_query=fake_wpa,
        )

        out_json = os.path.join(self.tmp, "rf_capabilities.json")
        data_dir = os.path.join(self.tmp, "data")
        report = passive_audit.run_passive_audit(output_path=out_json, data_dir=data_dir, env=env)

        # Schema & file existence
        passive_audit.validate_report_schema(report)
        self.assertTrue(os.path.isfile(out_json))
        self.assertTrue(os.path.isdir(report["raw_logs_dir"]))
        for raw_name in (
            "raw_system.txt",
            "raw_wifi.txt",
            "raw_ble.txt",
            "raw_lte_diag.txt",
            "raw_gnss.txt",
            "raw_imu.txt",
            "daemon_health.json",
        ):
            self.assertTrue(os.path.isfile(os.path.join(report["raw_logs_dir"], raw_name)))

        # Policy & daemon health
        self.assertFalse(report["policy"]["dev_diag_opened"])
        self.assertFalse(report["policy"]["con_mode_modified"])
        self.assertTrue(report["daemon_health"]["ok"])
        self.assertTrue(report["daemon_health"]["all_pids_unchanged"])

        # con_mode untouched
        self.assertEqual(os.path.getmtime(con_mode), con_mode_mtime_before)
        with open(con_mode, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "0\n")

        # Subsystem verdicts
        caps = report["capabilities"]
        self.assertEqual(caps["wifi"]["verdict"], "LIVE")
        self.assertEqual(caps["wifi"]["signal_poll"]["verdict"], "LIVE")
        self.assertEqual(caps["wifi"]["signal_poll"]["data"]["rssi_dbm"], -58)
        self.assertEqual(caps["wifi"]["status"]["verdict"], "LIVE")
        self.assertEqual(caps["wifi"]["scan_results"]["data"]["bss_count"], 2)
        self.assertTrue(caps["wifi"]["scan_results"]["data"]["band_5ghz_seen"])
        self.assertEqual(caps["wifi"]["rtt_80211mc"]["verdict"], "UNAVAILABLE")
        self.assertEqual(caps["wifi"]["con_mode"]["verdict"], "LIVE")
        self.assertEqual(caps["wifi"]["con_mode"]["data"]["current_value"], 0)

        self.assertEqual(caps["ble"]["verdict"], "STANDBY")
        self.assertEqual(caps["lte_diag"]["verdict"], "LIVE")
        self.assertTrue(caps["lte_diag"]["data"]["lte_watch_holding_diag"])
        self.assertFalse(caps["lte_diag"]["data"]["contention_detected"])
        self.assertFalse(caps["lte_diag"]["data"]["dev_diag_opened"])

        self.assertEqual(caps["gnss"]["verdict"], "STANDBY")
        self.assertTrue(caps["gnss"]["data"]["libloc_stub_detected"])

        self.assertEqual(caps["slpi_qmi_imu"]["verdict"], "LIVE")
        self.assertIn("accelerometer", caps["slpi_qmi_imu"]["data"]["slpi_qmi_sensors"])
        self.assertIn("gyroscope", caps["slpi_qmi_imu"]["data"]["slpi_qmi_sensors"])

    def test_passive_audit_cli_on_host_and_rejects_production_output(self):
        out_json = os.path.join(self.tmp, "host_caps.json")
        data_dir = os.path.join(self.tmp, "host_data")
        res = subprocess.run(
            [
                sys.executable,
                os.path.join(AUDIT_DIR, "passive_audit.py"),
                "--output",
                out_json,
                "--data-dir",
                data_dir,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        with open(out_json, "r", encoding="utf-8") as fh:
            report = json.load(fh)
        passive_audit.validate_report_schema(report)

        # Reject production output path
        bad = subprocess.run(
            [
                sys.executable,
                os.path.join(AUDIT_DIR, "passive_audit.py"),
                "--output",
                "/data/adb/edge-core/rf_capabilities.json",
                "--data-dir",
                data_dir,
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(bad.returncode, 2)
        self.assertIn("BLOCKED", bad.stderr)


class TestLegacyProbesFailClosed(unittest.TestCase):
    def test_all_quarantined_legacy_scripts_fail_closed(self):
        for name in ("direct2.py", "lte_restart.py", "atdrv.py", "atdrv2.py", "ld_test.py"):
            script = os.path.join(LEGACY_DIR, name)
            res = subprocess.run(
                [sys.executable, script],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res.returncode, 2, f"{name} should fail closed with rc=2")
            self.assertIn("[LAB-GUARD] REFUSED", res.stderr)

        # ld_test.py also fails closed if explicitly pointed at /data/adb/edge-core
        res_prod = subprocess.run(
            [
                sys.executable,
                os.path.join(LEGACY_DIR, "ld_test.py"),
                "--lab-dir",
                "/data/adb/edge-core",
                "--once",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(res_prod.returncode, 2)
        self.assertIn("[LAB-GUARD] REFUSED", res_prod.stderr)


if __name__ == "__main__":
    unittest.main()
