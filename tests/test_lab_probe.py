#!/usr/bin/env python3
"""Offline unit tests for deck/lab/hw_probe.py and deck/lab/lab_runner.py."""

import json
import os
import subprocess
import sys
import tempfile
import unittest


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LAB_DIR = os.path.join(REPO_ROOT, "deck", "lab")
sys.path.insert(0, LAB_DIR)

import hw_probe  # noqa: E402
import lab_runner  # noqa: E402


def _write_file(root, rel_path, content):
    full = os.path.join(root, rel_path.lstrip("/"))
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as fh:
        fh.write(content)
    return full


class TestHwProbeOffline(unittest.TestCase):
    def test_empty_root_reports_standby_or_unavailable_with_reasons(self):
        with tempfile.TemporaryDirectory(prefix="hw_probe_empty_") as empty_root:
            report = hw_probe.probe_hardware(fs_root=empty_root)
            self.assertTrue(report["zero_mock"])
            self.assertEqual(report["schema"], "ghost-deck.lab.hw_probe.v1")

            for section in (
                "soc",
                "kernel",
                "android",
                "sysfs",
                "diag",
                "usb",
                "alsa",
                "sensors",
                "gpu_dsp",
            ):
                data = report[section]
                self.assertIn(
                    data["status"],
                    ("STANDBY", "UNAVAILABLE"),
                    f"section {section} should not report LIVE on empty root: {data}",
                )
                self.assertTrue(
                    isinstance(data.get("reason"), str) and len(data["reason"]) > 0,
                    f"section {section} must include an explicit reason string: {data}",
                )

            # Verify zero mocked hardware strings leaked in
            self.assertIsNone(report["soc"]["hardware"])
            self.assertIsNone(report["android"]["release"])
            self.assertFalse(report["diag"]["opened"])
            self.assertFalse(report["sysfs"]["mounted"])
            self.assertEqual(report["sysfs"]["paths_live"], 0)

    def test_msm8953_android_711_fixture_reports_live_without_opening_diag(self):
        with tempfile.TemporaryDirectory(prefix="hw_probe_msm8953_") as root:
            # SoC + Kernel + Android 7.1.1 baseline
            _write_file(
                root,
                "/proc/cpuinfo",
                "processor\t: 0\nprocessor\t: 1\nHardware\t: Qualcomm Technologies, Inc MSM8953\n",
            )
            _write_file(root, "/sys/devices/soc0/soc_id", "293\n")
            _write_file(root, "/sys/devices/soc0/machine", "MSM8953\n")
            _write_file(root, "/sys/devices/soc0/family", "Snapdragon\n")
            _write_file(
                root,
                "/proc/version",
                "Linux version 3.18.31-perf (gcc version 4.9) #1 SMP PREEMPT aarch64\n",
            )
            _write_file(
                root,
                "/system/build.prop",
                "\n".join([
                    "ro.build.version.release=7.1.1",
                    "ro.build.version.sdk=25",
                    "ro.product.model=Lenovo TB-X704V",
                    "ro.product.device=TB-X704V",
                    "ro.board.platform=msm8953",
                ]) + "\n",
            )

            # /sys mount & production sysfs paths
            _write_file(
                root,
                "/proc/mounts",
                "proc /proc proc rw,relatime 0 0\nsysfs /sys sysfs rw,seclabel,relatime 0 0\n",
            )
            _write_file(root, "/sys/class/power_supply/battery/capacity", "84\n")
            _write_file(root, "/sys/class/power_supply/usb/online", "1\n")
            os.makedirs(os.path.join(root, "sys/block/zram0"), exist_ok=True)
            _write_file(root, "/sys/class/thermal/thermal_zone0/temp", "340\n")
            _write_file(root, "/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq", "1401600\n")
            _write_file(root, "/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor", "interactive\n")
            _write_file(root, "/sys/module/lowmemorykiller/parameters/minfree", "18432,23040,27648\n")
            _write_file(root, "/sys/class/leds/lcd-backlight/brightness", "128\n")
            _write_file(root, "/sys/class/leds/lcd-backlight/max_brightness", "255\n")

            # USB device
            os.makedirs(os.path.join(root, "dev/bus/usb/001"), exist_ok=True)
            _write_file(root, "/dev/bus/usb/001/001", "")
            _write_file(root, "/sys/bus/usb/devices/1-1/idVendor", "05c6\n")
            _write_file(root, "/sys/bus/usb/devices/1-1/idProduct", "901d\n")
            _write_file(root, "/sys/bus/usb/devices/1-1/product", "Qualcomm DIAG\n")

            # /dev/diag chmod 000 so open() would raise PermissionError; lstat() must succeed
            diag_file = _write_file(root, "/dev/diag", "")
            os.chmod(diag_file, 0o000)

            # ALSA + Sensors + partial GPU/DSP
            _write_file(root, "/proc/asound/cards", " 0 [msm8953sndcard ]: msm8953-snd-car\n")
            _write_file(root, "/proc/asound/pcm", "00-00: MultiMedia1 (*) :  : playback 1 : capture 1\n")
            _write_file(root, "/sys/class/input/event0/device/name", "gpio-keys\n")
            _write_file(root, "/sys/bus/iio/devices/iio:device0/name", "bma2x2-accel\n")
            _write_file(root, "/dev/kgsl-3d0", "")

            try:
                report = hw_probe.probe_hardware(fs_root=root)
            finally:
                os.chmod(diag_file, 0o600)

            self.assertEqual(report["soc"]["status"], "LIVE")
            self.assertEqual(report["soc"]["soc_machine"], "MSM8953")
            self.assertEqual(report["soc"]["processors"], 2)

            self.assertEqual(report["android"]["status"], "LIVE")
            self.assertEqual(report["android"]["release"], "7.1.1")
            self.assertEqual(report["android"]["device"], "TB-X704V")

            self.assertEqual(report["sysfs"]["status"], "LIVE")
            self.assertTrue(report["sysfs"]["mounted"])
            self.assertTrue(report["sysfs"]["rw"])
            self.assertEqual(report["sysfs"]["paths"]["battery_capacity"]["sample"], "84")
            self.assertEqual(report["sysfs"]["paths"]["sdcard_mmcblk1"]["status"], "STANDBY")

            self.assertEqual(report["diag"]["status"], "LIVE")
            self.assertFalse(report["diag"]["opened"])

            self.assertEqual(report["usb"]["status"], "LIVE")
            self.assertEqual(report["usb"]["sysfs_devices"][0]["vid"], "05c6")

            self.assertEqual(report["alsa"]["status"], "LIVE")
            self.assertEqual(report["sensors"]["status"], "LIVE")
            self.assertEqual(report["gpu_dsp"]["status"], "STANDBY")
            self.assertIn("/dev/adsprpc-smd", report["gpu_dsp"]["reason"])

    def test_cli_outputs_valid_json_and_writes_out_file(self):
        with tempfile.TemporaryDirectory(prefix="hw_probe_cli_") as tmp:
            out_file = os.path.join(tmp, "state", "probe.json")
            res = subprocess.run(
                [
                    sys.executable,
                    os.path.join(LAB_DIR, "hw_probe.py"),
                    "--root",
                    tmp,
                    "--out",
                    out_file,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            parsed = json.loads(res.stdout)
            self.assertTrue(parsed["zero_mock"])
            self.assertTrue(os.path.isfile(out_file))


class TestLabRunnerIsolation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="lab_runner_test_")
        self.lab_root = os.path.join(self.tmp.name, "lab")
        self.state_dir = os.path.join(self.lab_root, "state")
        os.makedirs(self.lab_root, exist_ok=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_passing_spike_writes_artifacts_only_to_state_dir(self):
        spike = _write_file(
            self.lab_root,
            "ok_spike.py",
            "import os\nprint('hello-lab', os.environ.get('DECK_LAB_MODE'))\n",
        )
        report = lab_runner.run_spike(
            script_path=spike,
            timeout_s=10,
            max_rss_mb=45,
            state_dir=self.state_dir,
            lab_root=self.lab_root,
        )
        self.assertEqual(report["status"], "OK")
        self.assertEqual(report["exit_code"], 0)
        for key in ("report", "stdout", "stderr"):
            p = report["artifacts"][key]
            self.assertTrue(os.path.isfile(p))
            self.assertEqual(os.path.dirname(p), self.state_dir)

    def test_failing_spike_exits_cleanly_and_records_failure(self):
        spike = _write_file(
            self.lab_root,
            "fail_spike.py",
            "import sys\nsys.stderr.write('boom\\n')\nsys.exit(7)\n",
        )
        report = lab_runner.run_spike(
            script_path=spike,
            timeout_s=10,
            max_rss_mb=45,
            state_dir=self.state_dir,
            lab_root=self.lab_root,
        )
        self.assertEqual(report["status"], "FAILED")
        self.assertEqual(report["exit_code"], 7)
        self.assertIn("7", report["reason"])

    def test_hanging_spike_is_killed_under_timeout(self):
        spike = _write_file(
            self.lab_root,
            "hang_spike.py",
            "import time\ntime.sleep(30)\n",
        )
        report = lab_runner.run_spike(
            script_path=spike,
            timeout_s=0.4,
            max_rss_mb=45,
            state_dir=self.state_dir,
            lab_root=self.lab_root,
        )
        self.assertEqual(report["status"], "TIMEOUT")
        self.assertEqual(report["exit_code"], 124)
        self.assertLess(report["duration_s"], 5.0)

    def test_rss_ceiling_kills_memory_hog_spike(self):
        spike = _write_file(
            self.lab_root,
            "mem_spike.py",
            "import time\nchunks = [bytearray(4 * 1024 * 1024) for _ in range(10)]\ntime.sleep(5)\n",
        )
        report = lab_runner.run_spike(
            script_path=spike,
            timeout_s=10,
            max_rss_mb=10,
            state_dir=self.state_dir,
            lab_root=self.lab_root,
        )
        self.assertEqual(report["status"], "KILLED_RSS_LIMIT")
        self.assertEqual(report["exit_code"], 137)
        self.assertGreater(report["peak_rss_mb"], 10.0)

    def test_refuses_script_outside_lab_dir_and_rss_above_50mb(self):
        outside = _write_file(self.tmp.name, "prod_daemon.py", "print('nope')\n")
        with self.assertRaises(PermissionError):
            lab_runner.run_spike(
                script_path=outside,
                timeout_s=5,
                max_rss_mb=45,
                state_dir=self.state_dir,
                lab_root=self.lab_root,
            )

        inside = _write_file(self.lab_root, "ok.py", "print('ok')\n")
        with self.assertRaises(ValueError):
            lab_runner.run_spike(
                script_path=inside,
                timeout_s=5,
                max_rss_mb=64,
                state_dir=self.state_dir,
                lab_root=self.lab_root,
            )

    def test_cli_flags_after_script_and_passthrough_args(self):
        res = subprocess.run(
            [
                sys.executable,
                os.path.join(LAB_DIR, "lab_runner.py"),
                os.path.join(LAB_DIR, "hw_probe.py"),
                "--timeout",
                "10",
                "--max-rss-mb",
                "45",
                "--state-dir",
                self.state_dir,
                "--",
                "--root",
                self.tmp.name,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        report = json.loads(res.stdout)
        self.assertEqual(report["status"], "OK")
        self.assertEqual(report["timeout_s"], 10.0)
        self.assertEqual(report["max_rss_mb"], 45.0)
        self.assertEqual(report["args"], ["--root", self.tmp.name])

    def test_production_watchdog_files_excludes_lab_scripts(self):
        watchdog_path = os.path.join(REPO_ROOT, "deck", "deck_watchdog.sh")
        with open(watchdog_path, "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("FILES="):
                    self.assertNotIn("lab", line)
                    self.assertNotIn("hw_probe", line)
                    self.assertNotIn("lab_runner", line)
                    return
        self.fail("FILES= definition not found in deck/deck_watchdog.sh")


if __name__ == "__main__":
    unittest.main()
