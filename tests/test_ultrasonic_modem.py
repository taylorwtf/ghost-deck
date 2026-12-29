#!/usr/bin/env python3
"""Offline unit tests for deck/lab/ultrasonic_modem (Stage 1 HF sweep & Stage 2 FSK modem)."""

from __future__ import annotations

import fcntl
import json
import math
import os
import random
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab import runtime
from deck.lab.ultrasonic_modem import (
    ALSA_LOCK,
    DEFAULT_EVENTS_JSONL_PATH,
    DEFAULT_LOCK_FILE,
    DEFAULT_OUT_DIR,
    DEFAULT_SWEEP_REPORT_PATH,
    ENV_OPT_IN,
    STANDBY,
    STANDBY_ALSA_BUSY,
    STANDBY_HALF_DUPLEX_NO_LOOPBACK,
    STANDBY_HF_UNUSABLE,
    STANDBY_LOCK_CONTENDED,
    STANDBY_NO_BINARY,
    STANDBY_OPT_IN_REQUIRED,
    STANDBY_UNSUPPORTED_RATE,
    UNVERIFIED_HARDWARE_ASSUMPTIONS,
    hf_sweep,
    modem,
)


def _write_executable(path: str, content: str) -> str:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _add_awgn(samples, sigma: float, seed: int = 1234):
    rng = random.Random(seed)
    return [max(-1.0, min(1.0, s + rng.gauss(0.0, sigma))) for s in samples]


class TestStandbyLockingAndIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_ultrasonic_test_")
        self.alsa_lock = os.path.join(self.tmpdir, "alsa_pcm0c8.lock")
        self.inst_lock = os.path.join(self.tmpdir, "ultrasonic_modem.lock")
        self.report_path = os.path.join(self.tmpdir, "hf_sweep_report.json")
        self.jsonl_path = os.path.join(self.tmpdir, "ultrasonic_modem.jsonl")
        self.sentinel = os.path.join(self.tmpdir, "spawned.sentinel")

        self.sentinel_bin = _write_executable(
            os.path.join(self.tmpdir, "sentinel_audio.py"),
            "#!/usr/bin/env python3\n"
            f"with open({self.sentinel!r}, 'w') as fh:\n"
            "    fh.write('spawned')\n",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_unverified_hardware_assumptions_tracked(self) -> None:
        expected_keys = {
            "codec_48khz_96khz_support",
            "microphone_rolloff_above_18khz",
            "speaker_rolloff_above_18khz",
            "dual_mic_stereo_routing",
            "concurrent_tinyplay_capture_duplex",
        }
        self.assertEqual(set(UNVERIFIED_HARDWARE_ASSUMPTIONS.keys()), expected_keys)
        for key, val in UNVERIFIED_HARDWARE_ASSUMPTIONS.items():
            self.assertEqual(val, "UNVERIFIED_ON_DEVICE", f"{key} must start UNVERIFIED_ON_DEVICE")

    def test_runtime_paths_isolated_under_data_local_lab(self) -> None:
        for path_val in (
            DEFAULT_OUT_DIR,
            DEFAULT_LOCK_FILE,
            DEFAULT_SWEEP_REPORT_PATH,
            DEFAULT_EVENTS_JSONL_PATH,
        ):
            self.assertTrue(
                path_val.startswith("/data/local/lab/ultrasonic_modem"),
                f"Expected /data/local/lab/ultrasonic_modem path, got {path_val!r}",
            )
        self.assertEqual(ALSA_LOCK, "/root/deck/alsa_pcm0c8.lock")

    def test_stage1_standby_when_opt_in_unset(self) -> None:
        res = hf_sweep.run_hf_sweep(
            tinycap_bin=self.sentinel_bin,
            tinyplay_bin=self.sentinel_bin,
            alsa_lock=self.alsa_lock,
            lock_file=self.inst_lock,
            report_path=self.report_path,
            jsonl_path=self.jsonl_path,
            env={},
        )
        self.assertEqual(res["status"], STANDBY)
        self.assertTrue(res["standby"])
        self.assertEqual(res["reason"], STANDBY_OPT_IN_REQUIRED)
        self.assertFalse(os.path.exists(self.sentinel))

    def test_stage1_cli_exits_cleanly_with_standby_json_without_opt_in(self) -> None:
        env = dict(os.environ)
        env.pop(ENV_OPT_IN, None)
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "deck" / "lab" / "ultrasonic_modem" / "hf_sweep.py"),
                "--tinycap",
                self.sentinel_bin,
                "--tinyplay",
                self.sentinel_bin,
                "--alsa-lock",
                self.alsa_lock,
                "--lockfile",
                self.inst_lock,
                "--report",
                self.report_path,
                "--jsonl",
                self.jsonl_path,
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["status"], STANDBY)
        self.assertEqual(data["reason"], STANDBY_OPT_IN_REQUIRED)
        self.assertFalse(os.path.exists(self.sentinel))

    def test_stage1_and_stage2_standby_no_binary(self) -> None:
        missing = os.path.join(self.tmpdir, "missing_bin")
        opt_env = {ENV_OPT_IN: "1"}

        s1 = hf_sweep.run_hf_sweep(
            tinycap_bin=missing,
            tinyplay_bin=missing,
            alsa_lock=self.alsa_lock,
            lock_file=self.inst_lock,
            report_path=self.report_path,
            jsonl_path=self.jsonl_path,
            env=opt_env,
        )
        self.assertEqual(s1["status"], STANDBY_NO_BINARY)
        self.assertTrue(s1["standby"])

        tx = modem.transmit_packet(
            b"TEST",
            tinyplay_bin=missing,
            alsa_lock=self.alsa_lock,
            lock_file=self.inst_lock,
            jsonl_path=self.jsonl_path,
            env=opt_env,
        )
        self.assertEqual(tx["status"], STANDBY_NO_BINARY)

        rx = modem.receive_packet(
            tinycap_bin=missing,
            alsa_lock=self.alsa_lock,
            lock_file=self.inst_lock,
            jsonl_path=self.jsonl_path,
            env=opt_env,
        )
        self.assertEqual(rx["status"], STANDBY_NO_BINARY)

    def test_holding_alsa_lock_causes_immediate_standby_alsa_busy_zero_spawns(self) -> None:
        opt_env = {ENV_OPT_IN: "1"}
        with open(self.alsa_lock, "a+", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                s1 = hf_sweep.run_hf_sweep(
                    tinycap_bin=self.sentinel_bin,
                    tinyplay_bin=self.sentinel_bin,
                    alsa_lock=self.alsa_lock,
                    lock_file=self.inst_lock,
                    report_path=self.report_path,
                    jsonl_path=self.jsonl_path,
                    env=opt_env,
                )
                self.assertEqual(s1["status"], STANDBY_ALSA_BUSY)
                self.assertFalse(os.path.exists(self.sentinel))

                tx = modem.transmit_packet(
                    b"PTT-TEST",
                    tinyplay_bin=self.sentinel_bin,
                    alsa_lock=self.alsa_lock,
                    lock_file=self.inst_lock,
                    jsonl_path=self.jsonl_path,
                    env=opt_env,
                )
                self.assertEqual(tx["status"], STANDBY_ALSA_BUSY)
                self.assertFalse(os.path.exists(self.sentinel))

                rx = modem.receive_packet(
                    tinycap_bin=self.sentinel_bin,
                    alsa_lock=self.alsa_lock,
                    lock_file=self.inst_lock,
                    jsonl_path=self.jsonl_path,
                    env=opt_env,
                )
                self.assertEqual(rx["status"], STANDBY_ALSA_BUSY)
                self.assertFalse(os.path.exists(self.sentinel))
            finally:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)

    def test_holding_instance_lock_causes_standby_lock_contended(self) -> None:
        opt_env = {ENV_OPT_IN: "1"}
        with runtime.LabInstanceLock(self.inst_lock):
            s1 = hf_sweep.run_hf_sweep(
                tinycap_bin=self.sentinel_bin,
                tinyplay_bin=self.sentinel_bin,
                alsa_lock=self.alsa_lock,
                lock_file=self.inst_lock,
                report_path=self.report_path,
                jsonl_path=self.jsonl_path,
                env=opt_env,
            )
            self.assertEqual(s1["status"], STANDBY_LOCK_CONTENDED)
            self.assertFalse(os.path.exists(self.sentinel))

            tx = modem.transmit_packet(
                b"LOCK-TEST",
                tinyplay_bin=self.sentinel_bin,
                alsa_lock=self.alsa_lock,
                lock_file=self.inst_lock,
                jsonl_path=self.jsonl_path,
                env=opt_env,
            )
            self.assertEqual(tx["status"], STANDBY_LOCK_CONTENDED)
            self.assertFalse(os.path.exists(self.sentinel))

    def test_direct_chroot_style_help_execution(self) -> None:
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        for script in (
            REPO_ROOT / "deck" / "lab" / "ultrasonic_modem" / "hf_sweep.py",
            REPO_ROOT / "deck" / "lab" / "ultrasonic_modem" / "modem.py",
        ):
            proc = subprocess.run(
                [sys.executable, str(script), "--help"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"{script} failed: {proc.stderr}")


class TestStage1HfSweepAnalysisAndProbes(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_hf_sweep_test_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_analyze_tone_response_measures_snr_and_harmonics(self) -> None:
        # 96 kHz sample rate: 19 kHz fundamental + 38 kHz 2nd harmonic (in-band < 48 kHz Nyquist)
        fs = 96000
        n = 32768
        rng = random.Random(7)
        samples = [
            0.5 * math.sin(2.0 * math.pi * 19000.0 * i / fs)
            + 0.05 * math.sin(2.0 * math.pi * 38000.0 * i / fs)
            + rng.gauss(0.0, 0.002)
            for i in range(n)
        ]
        metrics = hf_sweep.analyze_tone_response(samples, fs, 19000.0)
        self.assertIsNotNone(metrics)
        self.assertGreater(metrics["snr_db"], 35.0)
        self.assertAlmostEqual(metrics["peak_hz"], 19000.0, delta=15.0)
        # 2nd harmonic amplitude 0.05 / 0.5 = 0.1 -> ~10% THD (-20 dB)
        self.assertGreater(metrics["thd_ratio"], 0.05)
        self.assertLess(metrics["thd_ratio"], 0.2)
        h2 = [h for h in metrics["harmonics"] if h["order"] == 2]
        self.assertEqual(len(h2), 1)
        self.assertFalse(h2[0]["aliased"])
        self.assertAlmostEqual(h2[0]["observed_hz"], 38000.0, delta=15.0)

    def test_select_passband_carriers_and_unusable_detection(self) -> None:
        bins_good = [
            {"status": "OK", "tone_hz": 18500.0, "metrics": {"snr_db": 12.0}},
            {"status": "OK", "tone_hz": 19000.0, "metrics": {"snr_db": 28.0}},
            {"status": "OK", "tone_hz": 19500.0, "metrics": {"snr_db": 22.0}},
            {"status": "OK", "tone_hz": 20000.0, "metrics": {"snr_db": 30.0}},
            {"status": "OK", "tone_hz": 20500.0, "metrics": {"snr_db": 25.0}},
            {"status": "OK", "tone_hz": 21000.0, "metrics": {"snr_db": 15.0}},
        ]
        pb = hf_sweep.select_passband_carriers(bins_good)
        self.assertTrue(pb["usable"])
        self.assertEqual(pb["recommended_bfsk_hz"], [19000.0, 20000.0])
        self.assertEqual(pb["recommended_4fsk_hz"], [19000.0, 19500.0, 20000.0, 20500.0])

        bins_bad = [
            {"status": "OK", "tone_hz": 19000.0, "metrics": {"snr_db": 4.0}},
            {"status": "OK", "tone_hz": 20000.0, "metrics": {"snr_db": 3.5}},
        ]
        pb_bad = hf_sweep.select_passband_carriers(bins_bad)
        self.assertFalse(pb_bad["usable"])
        self.assertEqual(pb_bad["recommended_bfsk_hz"], [])

    def test_stubbed_sweep_passband_ok_and_hf_unusable(self) -> None:
        stub_play = _write_executable(
            os.path.join(self.tmpdir, "stub_tinyplay.py"),
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "sys.exit(0)\n",
        )
        # Stub tinycap that writes a WAV containing 19 kHz and 20 kHz tones (simulating good HF)
        stub_cap_good = _write_executable(
            os.path.join(self.tmpdir, "stub_tinycap_good.py"),
            "#!/usr/bin/env python3\n"
            "import math, random, signal, struct, sys, time, wave\n"
            "out = sys.argv[1]\n"
            "rate = int(sys.argv[sys.argv.index('-r') + 1])\n"
            "running = True\n"
            "def _stop(s, f):\n"
            "    global running\n"
            "    running = False\n"
            "signal.signal(signal.SIGINT, _stop)\n"
            "with open(out + '.ready', 'w') as rf:\n"
            "    rf.write('ready')\n"
            "while running:\n"
            "    time.sleep(0.01)\n"
            "n = min(rate // 2, 24000)\n"
            "rng = random.Random(1)\n"
            "vals = [int(round(32767 * max(-0.99, min(0.99, "
            "0.4 * math.sin(2*math.pi*19000*i/rate) + "
            "0.4 * math.sin(2*math.pi*20000*i/rate) + "
            "rng.gauss(0, 0.002))))) for i in range(n)]\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(rate)\n"
            "    wf.writeframes(struct.pack('<%dh' % len(vals), *vals))\n"
            "sys.exit(0)\n",
        )
        # Stub tinycap that writes only low-frequency noise (simulating steep mic rolloff >18 kHz)
        stub_cap_rolloff = _write_executable(
            os.path.join(self.tmpdir, "stub_tinycap_rolloff.py"),
            "#!/usr/bin/env python3\n"
            "import random, signal, struct, sys, time, wave\n"
            "out = sys.argv[1]\n"
            "rate = int(sys.argv[sys.argv.index('-r') + 1])\n"
            "running = True\n"
            "def _stop(s, f):\n"
            "    global running\n"
            "    running = False\n"
            "signal.signal(signal.SIGINT, _stop)\n"
            "with open(out + '.ready', 'w') as rf:\n"
            "    rf.write('ready')\n"
            "while running:\n"
            "    time.sleep(0.01)\n"
            "n = min(rate // 2, 16384)\n"
            "rng = random.Random(2)\n"
            "vals = [int(round(32767 * max(-0.99, min(0.99, rng.gauss(0, 0.01))))) for _ in range(n)]\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(rate)\n"
            "    wf.writeframes(struct.pack('<%dh' % len(vals), *vals))\n"
            "sys.exit(0)\n",
        )

        report_good = os.path.join(self.tmpdir, "good_report.json")
        jsonl_good = os.path.join(self.tmpdir, "good.jsonl")
        res_good = hf_sweep.run_hf_sweep(
            rates=(48000,),
            freqs_hz=(19000.0, 20000.0),
            window_s=1.0,
            tinycap_bin=stub_cap_good,
            tinyplay_bin=stub_play,
            alsa_lock=os.path.join(self.tmpdir, "alsa1.lock"),
            lock_file=os.path.join(self.tmpdir, "inst1.lock"),
            report_path=report_good,
            jsonl_path=jsonl_good,
            env={ENV_OPT_IN: "1"},
        )
        self.assertEqual(res_good["status"], "OK")
        self.assertTrue(res_good["passband"]["usable"])
        self.assertEqual(res_good["passband"]["recommended_bfsk_hz"], [19000.0, 20000.0])
        self.assertEqual(res_good["duplex_probe"]["sequential_half_duplex"]["status"], "OK")
        self.assertEqual(res_good["duplex_probe"]["concurrent_duplex"]["status"], "OK")
        self.assertFalse(res_good["graduation_gates"]["ready_for_production_graduation"])
        self.assertTrue(os.path.isfile(report_good))
        self.assertEqual(
            modem.load_carriers_from_sweep_report(report_good, modulation="bfsk"),
            (19000.0, 20000.0),
        )

        res_bad = hf_sweep.run_hf_sweep(
            rates=(48000,),
            freqs_hz=(19000.0, 20000.0),
            window_s=1.0,
            tinycap_bin=stub_cap_rolloff,
            tinyplay_bin=stub_play,
            alsa_lock=os.path.join(self.tmpdir, "alsa2.lock"),
            lock_file=os.path.join(self.tmpdir, "inst2.lock"),
            report_path=os.path.join(self.tmpdir, "bad_report.json"),
            jsonl_path=os.path.join(self.tmpdir, "bad.jsonl"),
            env={ENV_OPT_IN: "1"},
        )
        self.assertEqual(res_bad["status"], STANDBY_HF_UNUSABLE)
        self.assertTrue(res_bad["standby"])
        self.assertFalse(res_bad["passband"]["usable"])

    def test_sequential_probe_does_not_score_post_playback_silence(self) -> None:
        from unittest import mock

        stub_play = _write_executable(
            os.path.join(self.tmpdir, "seq_play.py"),
            "#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n",
        )
        stub_cap = _write_executable(
            os.path.join(self.tmpdir, "seq_cap.py"),
            "#!/usr/bin/env python3\n"
            "import random, struct, sys, wave\n"
            "out = sys.argv[1]\n"
            "rate = int(sys.argv[sys.argv.index('-r') + 1])\n"
            "rng = random.Random(11)\n"
            "vals = [int(round(32767 * max(-0.99, min(0.99, rng.gauss(0, 0.01))))) for _ in range(8192)]\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(rate)\n"
            "    wf.writeframes(struct.pack('<%dh' % len(vals), *vals))\n"
            "sys.exit(0)\n",
        )
        with mock.patch.object(hf_sweep, "analyze_tone_response") as mock_analyze:
            seq_res = hf_sweep.run_sequential_half_duplex_probe(
                rate=48000,
                tone_hz=19000.0,
                window_s=1.0,
                tinycap_bin=stub_cap,
                tinyplay_bin=stub_play,
                alsa_lock=os.path.join(self.tmpdir, "seq_alsa.lock"),
            )
        mock_analyze.assert_not_called()
        self.assertEqual(seq_res["status"], "OK")
        self.assertIsNone(seq_res["metrics"])
        self.assertFalse(seq_res["loopback_capable"])
        self.assertIn("TX-then-RX", seq_res.get("detail", ""))

    def test_half_duplex_sweep_skips_concurrent_bins_and_emits_no_loopback(self) -> None:
        from unittest import mock

        play_count_file = os.path.join(self.tmpdir, "play_count.txt")
        # Succeeds on Turn 1 (seq_probe), fails with exit 1 on concurrent probe
        half_duplex_play = _write_executable(
            os.path.join(self.tmpdir, "hd_play.py"),
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            f"p = {play_count_file!r}\n"
            "n = int(open(p).read()) if os.path.exists(p) else 0\n"
            "open(p, 'w').write(str(n + 1))\n"
            "sys.exit(0 if n == 0 else 1)\n",
        )
        stub_cap = _write_executable(
            os.path.join(self.tmpdir, "hd_cap.py"),
            "#!/usr/bin/env python3\n"
            "import random, signal, struct, sys, time, wave\n"
            "out = sys.argv[1]\n"
            "rate = int(sys.argv[sys.argv.index('-r') + 1])\n"
            "running = True\n"
            "def _stop(s, f):\n"
            "    global running\n"
            "    running = False\n"
            "signal.signal(signal.SIGINT, _stop)\n"
            "with open(out + '.ready', 'w') as rf:\n"
            "    rf.write('ready')\n"
            "while running:\n"
            "    time.sleep(0.01)\n"
            "rng = random.Random(3)\n"
            "vals = [int(round(32767 * max(-0.99, min(0.99, rng.gauss(0, 0.01))))) for _ in range(8192)]\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(rate)\n"
            "    wf.writeframes(struct.pack('<%dh' % len(vals), *vals))\n"
            "sys.exit(0)\n",
        )

        report_path = os.path.join(self.tmpdir, "hd_report.json")
        jsonl_path = os.path.join(self.tmpdir, "hd.jsonl")
        orig_conc = hf_sweep.run_concurrent_duplex_probe
        with mock.patch.object(
            hf_sweep, "run_concurrent_duplex_probe", wraps=orig_conc
        ) as mock_conc:
            res = hf_sweep.run_hf_sweep(
                rates=(48000, 96000),
                freqs_hz=(18500.0, 19000.0, 20000.0),
                window_s=1.0,
                tinycap_bin=stub_cap,
                tinyplay_bin=half_duplex_play,
                alsa_lock=os.path.join(self.tmpdir, "hd_alsa.lock"),
                lock_file=os.path.join(self.tmpdir, "hd_inst.lock"),
                report_path=report_path,
                jsonl_path=jsonl_path,
                env={ENV_OPT_IN: "1"},
            )

        # Only called once for conc_probe, never for the sweep bin loop
        self.assertEqual(mock_conc.call_count, 1)
        self.assertEqual(res["status"], STANDBY_HALF_DUPLEX_NO_LOOPBACK)
        self.assertTrue(res["standby"])
        self.assertEqual(res["reason"], STANDBY_HALF_DUPLEX_NO_LOOPBACK)
        self.assertEqual(res["sweep_bins"], [])
        self.assertEqual(res["duplex_probe"]["recommended_mode"], "half_duplex")
        seq = res["duplex_probe"]["sequential_half_duplex"]
        self.assertEqual(seq["status"], "OK")
        self.assertIsNone(seq["metrics"])
        self.assertFalse(seq["loopback_capable"])
        self.assertEqual(
            res["graduation_gates"]["stage_1_duplex_characterization"]["status"],
            "PASS",
        )
        self.assertFalse(res["graduation_gates"]["ready_for_production_graduation"])
        self.assertTrue(os.path.isfile(report_path))
        self.assertTrue(os.path.isfile(jsonl_path))
        with open(report_path, "r", encoding="utf-8") as fh:
            saved_report = json.load(fh)
        self.assertEqual(saved_report["status"], STANDBY_HALF_DUPLEX_NO_LOOPBACK)
        with open(jsonl_path, "r", encoding="utf-8") as fh:
            event = json.loads(fh.readline())
        self.assertEqual(event["status"], STANDBY_HALF_DUPLEX_NO_LOOPBACK)
        self.assertEqual(event["reason"], STANDBY_HALF_DUPLEX_NO_LOOPBACK)

    def test_both_seq_and_conc_probe_fail_skips_sweep_bins_with_unsupported_rate(self) -> None:
        from unittest import mock

        fail_bin = _write_executable(
            os.path.join(self.tmpdir, "fail_audio.py"),
            "#!/usr/bin/env python3\nimport sys\nsys.exit(1)\n",
        )
        report_path = os.path.join(self.tmpdir, "fail_report.json")
        jsonl_path = os.path.join(self.tmpdir, "fail.jsonl")
        orig_conc = hf_sweep.run_concurrent_duplex_probe
        with mock.patch.object(
            hf_sweep, "run_concurrent_duplex_probe", wraps=orig_conc
        ) as mock_conc:
            res = hf_sweep.run_hf_sweep(
                rates=(48000, 96000),
                freqs_hz=(18500.0, 19000.0, 20000.0),
                window_s=1.0,
                tinycap_bin=fail_bin,
                tinyplay_bin=fail_bin,
                alsa_lock=os.path.join(self.tmpdir, "fail_alsa.lock"),
                lock_file=os.path.join(self.tmpdir, "fail_inst.lock"),
                report_path=report_path,
                jsonl_path=jsonl_path,
                env={ENV_OPT_IN: "1"},
            )

        self.assertEqual(mock_conc.call_count, 0)
        self.assertEqual(res["status"], STANDBY_UNSUPPORTED_RATE)
        self.assertTrue(res["standby"])
        self.assertEqual(res["reason"], STANDBY_UNSUPPORTED_RATE)
        self.assertEqual(res["sweep_bins"], [])
        self.assertEqual(res["duplex_probe"]["recommended_mode"], "unsupported_rate")
        self.assertIsNone(res["duplex_probe"]["concurrent_duplex"])
        self.assertEqual(
            set(res["duplex_probe"]["per_rate"].keys()),
            {"48000", "96000"},
        )
        self.assertEqual(
            res["unverified_hardware_assumptions"]["concurrent_tinyplay_capture_duplex"],
            "UNVERIFIED_ON_DEVICE",
        )
        self.assertEqual(
            res["unverified_hardware_assumptions"]["codec_48khz_96khz_support"],
            "UNVERIFIED_ON_DEVICE",
        )
        self.assertTrue(os.path.isfile(report_path))
        self.assertTrue(os.path.isfile(jsonl_path))

    def test_multi_rate_fallback_sweeps_supported_rate_when_first_rate_fails(self) -> None:
        from unittest import mock

        # Play succeeds for 48 kHz WAVs and fails for 96 kHz WAVs
        rate_play = _write_executable(
            os.path.join(self.tmpdir, "rate_play.py"),
            "#!/usr/bin/env python3\n"
            "import sys, wave\n"
            "with wave.open(sys.argv[1], 'rb') as wf:\n"
            "    rate = wf.getframerate()\n"
            "sys.exit(0 if rate == 48000 else 1)\n",
        )
        # Capture succeeds at 48 kHz with strong 19 kHz + 20 kHz tones, fails at 96 kHz
        rate_cap = _write_executable(
            os.path.join(self.tmpdir, "rate_cap.py"),
            "#!/usr/bin/env python3\n"
            "import math, random, signal, struct, sys, time, wave\n"
            "out = sys.argv[1]\n"
            "rate = int(sys.argv[sys.argv.index('-r') + 1])\n"
            "if rate != 48000:\n"
            "    sys.exit(1)\n"
            "running = True\n"
            "def _stop(s, f):\n"
            "    global running\n"
            "    running = False\n"
            "signal.signal(signal.SIGINT, _stop)\n"
            "with open(out + '.ready', 'w') as rf:\n"
            "    rf.write('ready')\n"
            "while running:\n"
            "    time.sleep(0.01)\n"
            "n = 16384\n"
            "rng = random.Random(7)\n"
            "vals = [int(round(32767 * max(-0.99, min(0.99, "
            "0.4 * math.sin(2*math.pi*19000*i/rate) + "
            "0.4 * math.sin(2*math.pi*20000*i/rate) + "
            "rng.gauss(0, 0.002))))) for i in range(n)]\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(rate)\n"
            "    wf.writeframes(struct.pack('<%dh' % len(vals), *vals))\n"
            "sys.exit(0)\n",
        )

        report_path = os.path.join(self.tmpdir, "fallback_report.json")
        jsonl_path = os.path.join(self.tmpdir, "fallback.jsonl")
        orig_conc = hf_sweep.run_concurrent_duplex_probe
        with mock.patch.object(
            hf_sweep, "run_concurrent_duplex_probe", wraps=orig_conc
        ) as mock_conc:
            res = hf_sweep.run_hf_sweep(
                rates=(96000, 48000),
                freqs_hz=(19000.0, 20000.0),
                window_s=1.0,
                tinycap_bin=rate_cap,
                tinyplay_bin=rate_play,
                alsa_lock=os.path.join(self.tmpdir, "fb_alsa.lock"),
                lock_file=os.path.join(self.tmpdir, "fb_inst.lock"),
                report_path=report_path,
                jsonl_path=jsonl_path,
                env={ENV_OPT_IN: "1"},
            )

        # 1 concurrent probe at 48 kHz + 2 sweep bins at 48 kHz (96 kHz skipped)
        self.assertEqual(mock_conc.call_count, 3)
        self.assertEqual(res["status"], "OK")
        self.assertFalse(res["standby"])
        self.assertEqual(
            res["duplex_probe"]["recommended_mode"],
            "half_duplex_default_duplex_capable",
        )
        self.assertEqual(res["duplex_probe"]["sequential_half_duplex"]["rate_hz"], 48000)
        self.assertEqual(res["duplex_probe"]["sequential_half_duplex"]["status"], "OK")
        self.assertEqual(res["duplex_probe"]["concurrent_duplex"]["rate_hz"], 48000)
        self.assertEqual(res["duplex_probe"]["concurrent_duplex"]["status"], "OK")
        per_rate = res["duplex_probe"]["per_rate"]
        self.assertEqual(per_rate["96000"]["sequential_half_duplex"]["status"], STANDBY_UNSUPPORTED_RATE)
        self.assertIsNone(per_rate["96000"]["concurrent_duplex"])
        self.assertEqual(per_rate["48000"]["sequential_half_duplex"]["status"], "OK")
        self.assertEqual(per_rate["48000"]["concurrent_duplex"]["status"], "OK")
        self.assertEqual(len(res["sweep_bins"]), 2)
        self.assertTrue(all(b["rate_hz"] == 48000 and b["status"] == "OK" for b in res["sweep_bins"]))
        self.assertTrue(res["passband"]["usable"])
        self.assertEqual(res["passband"]["recommended_bfsk_hz"], [19000.0, 20000.0])
        self.assertEqual(
            res["unverified_hardware_assumptions"]["codec_48khz_96khz_support"],
            "VERIFIED_PARTIAL_48000",
        )
        self.assertEqual(
            res["unverified_hardware_assumptions"]["concurrent_tinyplay_capture_duplex"],
            "VERIFIED_CONCURRENT_OK",
        )

    def test_true_half_duplex_updates_codec_support_assumption(self) -> None:
        # Succeeds for sequential half-duplex (short <=0.6s WAV) and fails for concurrent (>0.9s WAV)
        hd_play = _write_executable(
            os.path.join(self.tmpdir, "hd_both_play.py"),
            "#!/usr/bin/env python3\n"
            "import sys, wave\n"
            "with wave.open(sys.argv[1], 'rb') as wf:\n"
            "    dur = wf.getnframes() / float(wf.getframerate())\n"
            "sys.exit(0 if dur <= 0.7 else 1)\n",
        )
        hd_cap = _write_executable(
            os.path.join(self.tmpdir, "hd_both_cap.py"),
            "#!/usr/bin/env python3\n"
            "import random, signal, struct, sys, time, wave\n"
            "out = sys.argv[1]\n"
            "rate = int(sys.argv[sys.argv.index('-r') + 1])\n"
            "running = True\n"
            "def _stop(s, f):\n"
            "    global running\n"
            "    running = False\n"
            "signal.signal(signal.SIGINT, _stop)\n"
            "with open(out + '.ready', 'w') as rf:\n"
            "    rf.write('ready')\n"
            "while running:\n"
            "    time.sleep(0.01)\n"
            "rng = random.Random(5)\n"
            "vals = [int(round(32767 * max(-0.99, min(0.99, rng.gauss(0, 0.01))))) for _ in range(8192)]\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(rate)\n"
            "    wf.writeframes(struct.pack('<%dh' % len(vals), *vals))\n"
            "sys.exit(0)\n",
        )

        res = hf_sweep.run_hf_sweep(
            rates=(48000, 96000),
            freqs_hz=(19000.0, 20000.0),
            window_s=1.0,
            tinycap_bin=hd_cap,
            tinyplay_bin=hd_play,
            alsa_lock=os.path.join(self.tmpdir, "hd_both_alsa.lock"),
            lock_file=os.path.join(self.tmpdir, "hd_both_inst.lock"),
            report_path=os.path.join(self.tmpdir, "hd_both_report.json"),
            jsonl_path=os.path.join(self.tmpdir, "hd_both.jsonl"),
            env={ENV_OPT_IN: "1"},
        )

        self.assertEqual(res["status"], STANDBY_HALF_DUPLEX_NO_LOOPBACK)
        self.assertTrue(res["standby"])
        self.assertEqual(res["duplex_probe"]["recommended_mode"], "half_duplex")
        self.assertEqual(res["sweep_bins"], [])
        self.assertEqual(
            res["unverified_hardware_assumptions"]["codec_48khz_96khz_support"],
            "VERIFIED_48K_96K",
        )
        self.assertEqual(
            res["unverified_hardware_assumptions"]["concurrent_tinyplay_capture_duplex"],
            "FAILED_USE_HALF_DUPLEX",
        )

    def test_empty_rates_defaults_to_48khz_and_stop_between_probes_yields(self) -> None:
        from unittest import mock

        with (
            mock.patch.object(hf_sweep.acoustic_probe, "is_executable", return_value=True),
            mock.patch.object(
                hf_sweep,
                "run_sequential_half_duplex_probe",
                return_value={"status": STANDBY_UNSUPPORTED_RATE, "rate_hz": 48000},
            ) as mock_seq,
            mock.patch.object(hf_sweep, "run_concurrent_duplex_probe") as mock_conc,
        ):
            res_empty = hf_sweep.run_hf_sweep(
                rates=(),
                freqs_hz=(19000.0,),
                window_s=1.0,
                alsa_lock=os.path.join(self.tmpdir, "empty_alsa.lock"),
                lock_file=os.path.join(self.tmpdir, "empty_inst.lock"),
                report_path=os.path.join(self.tmpdir, "empty_report.json"),
                jsonl_path=os.path.join(self.tmpdir, "empty.jsonl"),
                env={ENV_OPT_IN: "1"},
            )
        self.assertEqual(res_empty["rates_hz"], [48000])
        self.assertEqual(mock_seq.call_count, 1)
        self.assertEqual(mock_seq.call_args.kwargs["rate"], 48000)
        mock_conc.assert_not_called()

        # Simulate stop signal arriving after first rate probe completes
        stop_calls = [False, True]
        with (
            mock.patch.object(hf_sweep.acoustic_probe, "is_executable", return_value=True),
            mock.patch.object(
                hf_sweep.acoustic_probe,
                "stop_requested",
                side_effect=lambda: stop_calls.pop(0) if stop_calls else True,
            ),
            mock.patch.object(
                hf_sweep,
                "run_sequential_half_duplex_probe",
                return_value={"status": STANDBY_UNSUPPORTED_RATE, "rate_hz": 96000},
            ) as mock_seq_stop,
        ):
            res_stop = hf_sweep.run_hf_sweep(
                rates=(96000, 48000),
                freqs_hz=(19000.0,),
                window_s=1.0,
                alsa_lock=os.path.join(self.tmpdir, "stop_alsa.lock"),
                lock_file=os.path.join(self.tmpdir, "stop_inst.lock"),
                report_path=os.path.join(self.tmpdir, "stop_report.json"),
                jsonl_path=os.path.join(self.tmpdir, "stop.jsonl"),
                env={ENV_OPT_IN: "1"},
            )
        self.assertEqual(res_stop["status"], STANDBY_ALSA_BUSY)
        self.assertEqual(mock_seq_stop.call_count, 1)


class TestStage2UltrasonicModem(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_modem_test_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_crc16_ccitt_standard_vector(self) -> None:
        self.assertEqual(modem.crc16_ccitt(b"123456789"), 0x29B1)

    def test_hamming74_and_rep3_correct_single_bit_errors(self) -> None:
        payload = bytes(range(32))

        # Hamming(7,4): flip 1 bit in every single 7-bit codeword
        h_bits = modem.hamming74_encode(payload)
        for cw_idx in range(len(h_bits) // 7):
            h_bits[cw_idx * 7 + (cw_idx % 7)] ^= 1
        decoded_h, corr_h = modem.hamming74_decode(h_bits)
        self.assertEqual(decoded_h, payload)
        self.assertEqual(corr_h, len(payload) * 2)

        # Repetition-3: flip 1 bit in every triplet
        r_bits = modem.rep3_encode(payload)
        for t_idx in range(len(r_bits) // 3):
            r_bits[t_idx * 3 + (t_idx % 3)] ^= 1
        decoded_r, corr_r = modem.rep3_decode(r_bits)
        self.assertEqual(decoded_r, payload)
        self.assertEqual(corr_r, len(payload) * 8)

    def test_bfsk_32byte_awgn_and_frequency_offset_loopback(self) -> None:
        carriers = (19000.0, 20000.0)
        # Test multiple 32-byte payloads across +/- frequency offsets and AWGN
        offsets_hz = (-55.0, 0.0, 48.0)
        for idx, cfo in enumerate(offsets_hz):
            payload = bytes(((idx * 37 + i * 13) & 0xFF) for i in range(32))
            shifted_tx_carriers = tuple(f + cfo for f in carriers)
            mod = modem.modulate_packet(
                payload,
                modulation=modem.MOD_BFSK,
                fec=modem.FEC_HAMMING74,
                carriers_hz=shifted_tx_carriers,
                sample_rate=48000,
                lead_silence_s=0.031,  # non-aligned offset
                tail_silence_s=0.025,
            )
            # Fits inside bounded 1.0-2.0 s capture window
            self.assertLessEqual(mod["duration_s"], 1.5)

            noisy = _add_awgn(mod["samples"], sigma=0.18, seed=100 + idx)
            demod = modem.demodulate_samples(
                noisy,
                modulation=modem.MOD_BFSK,
                fec=modem.FEC_HAMMING74,
                carriers_hz=carriers,
                sample_rate=48000,
            )
            self.assertTrue(demod["decoded"], f"BFSK decode failed for cfo={cfo}: {demod}")
            self.assertTrue(demod["crc_ok"])
            self.assertEqual(demod["payload"], payload)
            self.assertEqual(modem.measure_ber(payload, demod["payload"])["ber"], 0.0)
            self.assertAlmostEqual(demod["cfo_hz"], cfo, delta=18.0)

    def test_4fsk_32byte_awgn_and_frequency_offset_loopback(self) -> None:
        carriers = (19000.0, 19500.0, 20000.0, 20500.0)
        for idx, cfo in enumerate((-42.0, 39.0)):
            payload = bytes(((idx * 53 + i * 19 + 7) & 0xFF) for i in range(32))
            shifted_tx_carriers = tuple(f + cfo for f in carriers)
            mod = modem.modulate_packet(
                payload,
                modulation=modem.MOD_4FSK,
                fec=modem.FEC_HAMMING74,
                carriers_hz=shifted_tx_carriers,
                sample_rate=48000,
                lead_silence_s=0.023,
                tail_silence_s=0.02,
            )
            self.assertLessEqual(mod["duration_s"], 1.5)

            noisy = _add_awgn(mod["samples"], sigma=0.14, seed=200 + idx)
            demod = modem.demodulate_samples(
                noisy,
                modulation=modem.MOD_4FSK,
                fec=modem.FEC_HAMMING74,
                carriers_hz=carriers,
                sample_rate=48000,
            )
            self.assertTrue(demod["decoded"], f"4-FSK decode failed for cfo={cfo}: {demod}")
            self.assertTrue(demod["crc_ok"])
            self.assertEqual(demod["payload"], payload)
            self.assertEqual(modem.measure_ber(payload, demod["payload"])["ber"], 0.0)
            self.assertAlmostEqual(demod["cfo_hz"], cfo, delta=18.0)

    def test_bfsk_rep3_fec_corrects_injected_symbol_errors(self) -> None:
        carriers = (18500.0, 21500.0)
        payload = b"GHOST-DECK-REP3-FEC-TEST-32BYTES"
        self.assertEqual(len(payload), 32)
        mod = modem.modulate_packet(
            payload,
            modulation=modem.MOD_BFSK,
            fec=modem.FEC_REP3,
            carriers_hz=carriers,
            sample_rate=48000,
            lead_silence_s=0.02,
            tail_silence_s=0.02,
        )
        samples = list(mod["samples"])
        n_sym = mod["samples_per_symbol"]
        lead_n = int(round(48000 * 0.02))
        # Invert 6 isolated body symbols (within rep-3 + interleaver correction capacity)
        body_sym_start = 13 + (4 * 24)
        for k in range(6):
            sym_idx = body_sym_start + k * 2
            st = lead_n + sym_idx * n_sym
            # Replace symbol with opposite-tone high-energy burst to force bit flip
            for i in range(n_sym):
                t = i / 48000.0
                samples[st + i] = 0.8 * math.sin(2.0 * math.pi * carriers[k % 2] * t)

        demod = modem.demodulate_samples(
            samples,
            modulation=modem.MOD_BFSK,
            fec=modem.FEC_REP3,
            carriers_hz=carriers,
            sample_rate=48000,
        )
        self.assertTrue(demod["decoded"], f"FEC recovery failed: {demod}")
        self.assertTrue(demod["crc_ok"])
        self.assertGreater(demod["corrected_bits"], 0)
        self.assertEqual(demod["payload"], payload)

    def test_corrupted_frame_exceeding_fec_rejected_by_crc16(self) -> None:
        carriers = (19000.0, 20000.0)
        payload = b"0123456789ABCDEF0123456789ABCDEF"
        mod = modem.modulate_packet(
            payload,
            modulation=modem.MOD_BFSK,
            fec=modem.FEC_HAMMING74,
            carriers_hz=carriers,
            sample_rate=48000,
            lead_silence_s=0.02,
            tail_silence_s=0.02,
        )
        samples = list(mod["samples"])
        n_sym = mod["samples_per_symbol"]
        lead_n = int(round(48000 * 0.02))
        # Heavily corrupt the body (keeping preamble + header intact) so FEC capacity is exceeded
        body_start_sample = lead_n + (13 + 4 * 14) * n_sym
        rng = random.Random(999)
        for i in range(body_start_sample, len(samples)):
            samples[i] = rng.uniform(-0.9, 0.9)

        demod = modem.demodulate_samples(
            samples,
            modulation=modem.MOD_BFSK,
            fec=modem.FEC_HAMMING74,
            carriers_hz=carriers,
            sample_rate=48000,
        )
        self.assertFalse(demod["decoded"])
        self.assertFalse(demod["crc_ok"])
        self.assertEqual(demod["reason"], "CRC16_MISMATCH")
        self.assertIsNone(demod["payload"])

    def test_half_duplex_tx_rx_and_rotating_jsonl_cap(self) -> None:
        payload = b"SCOUT-NODE-TELEMETRY-PACKET-0001"
        wav_fixture = os.path.join(self.tmpdir, "airgap_sim.wav")
        mod = modem.modulate_packet(
            payload,
            modulation=modem.MOD_BFSK,
            fec=modem.FEC_HAMMING74,
            carriers_hz=(19000.0, 20000.0),
            sample_rate=48000,
        )
        modem.write_pcm16_wav(wav_fixture, _add_awgn(mod["samples"], 0.05, seed=77), 48000)

        stub_play = _write_executable(
            os.path.join(self.tmpdir, "stub_tinyplay.py"),
            "#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n",
        )
        stub_cap = _write_executable(
            os.path.join(self.tmpdir, "stub_tinycap.py"),
            "#!/usr/bin/env python3\n"
            "import shutil, sys\n"
            f"shutil.copyfile({wav_fixture!r}, sys.argv[1])\n"
            "sys.exit(0)\n",
        )

        jsonl_path = os.path.join(self.tmpdir, "modem_events.jsonl")
        cap_bytes = 2048
        opt_env = {ENV_OPT_IN: "1"}

        tx_res = modem.transmit_packet(
            payload,
            tinyplay_bin=stub_play,
            alsa_lock=os.path.join(self.tmpdir, "alsa.lock"),
            lock_file=os.path.join(self.tmpdir, "inst.lock"),
            jsonl_path=jsonl_path,
            max_jsonl_bytes=cap_bytes,
            env=opt_env,
        )
        self.assertEqual(tx_res["status"], "OK")
        self.assertEqual(tx_res["mode"], "half_duplex_tx")

        # Run multiple RX cycles to verify packet decode AND rotating JSONL cap enforcement
        for _ in range(10):
            rx_res = modem.receive_packet(
                window_s=1.0,
                tinycap_bin=stub_cap,
                alsa_lock=os.path.join(self.tmpdir, "alsa.lock"),
                lock_file=os.path.join(self.tmpdir, "inst.lock"),
                jsonl_path=jsonl_path,
                max_jsonl_bytes=cap_bytes,
                env=opt_env,
            )
            self.assertEqual(rx_res["status"], "OK")
            self.assertTrue(rx_res["decoded"])
            self.assertTrue(rx_res["crc_ok"])
            self.assertEqual(bytes.fromhex(rx_res["payload_hex"]), payload)

        writer = runtime.RotatingJsonlWriter(jsonl_path, max_total_bytes=cap_bytes)
        self.assertLessEqual(writer.total_bytes(), cap_bytes)

    def test_receive_packet_waits_for_slow_tinycap_and_yields_on_stop(self) -> None:
        import threading
        import time

        payload = b"STARTUP-SYNC-MODEM-RX-TEST-00001"
        wav_fixture = os.path.join(self.tmpdir, "slow_rx.wav")
        mod = modem.modulate_packet(
            payload,
            modulation=modem.MOD_BFSK,
            fec=modem.FEC_HAMMING74,
            carriers_hz=(19000.0, 20000.0),
            sample_rate=48000,
        )
        modem.write_pcm16_wav(wav_fixture, _add_awgn(mod["samples"], 0.05, seed=79), 48000)

        slow_cap = _write_executable(
            os.path.join(self.tmpdir, "slow_tinycap.py"),
            "#!/usr/bin/env python3\n"
            "import shutil, signal, sys, time, wave\n"
            "out = sys.argv[1]\n"
            "time.sleep(0.25)\n"
            "running = True\n"
            "def on_int(s, f):\n"
            "    global running\n"
            "    running = False\n"
            "signal.signal(signal.SIGINT, on_int)\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(1)\n"
            "    wf.setsampwidth(2)\n"
            "    wf.setframerate(48000)\n"
            "    wf.writeframes(b'')\n"
            "while running:\n"
            "    time.sleep(0.01)\n"
            f"shutil.copyfile({wav_fixture!r}, out)\n"
            "sys.exit(0)\n",
        )

        modem.acoustic_probe.reset_stop_flag()
        rx_res = modem.receive_packet(
            window_s=1.0,
            tinycap_bin=slow_cap,
            alsa_lock=os.path.join(self.tmpdir, "alsa_slow.lock"),
            lock_file=os.path.join(self.tmpdir, "inst_slow.lock"),
            jsonl_path=os.path.join(self.tmpdir, "slow.jsonl"),
            env={ENV_OPT_IN: "1"},
        )
        self.assertEqual(rx_res["status"], "OK")
        self.assertTrue(rx_res["decoded"])
        self.assertEqual(bytes.fromhex(rx_res["payload_hex"]), payload)

        silent_cap = _write_executable(
            os.path.join(self.tmpdir, "silent_tinycap.py"),
            "#!/usr/bin/env python3\nimport time\ntime.sleep(5)\n",
        )
        timer = threading.Timer(0.1, modem.acoustic_probe._handle_stop_signal, args=(15, None))
        timer.start()
        t0 = time.monotonic()
        try:
            yield_res = modem.receive_packet(
                window_s=1.5,
                tinycap_bin=silent_cap,
                alsa_lock=os.path.join(self.tmpdir, "alsa_yield.lock"),
                lock_file=os.path.join(self.tmpdir, "inst_yield.lock"),
                jsonl_path=os.path.join(self.tmpdir, "yield.jsonl"),
                env={ENV_OPT_IN: "1"},
            )
        finally:
            timer.cancel()
            modem.acoustic_probe.reset_stop_flag()
        self.assertEqual(yield_res["status"], STANDBY_ALSA_BUSY)
        self.assertLess(time.monotonic() - t0, 0.8)


class TestUltrasonicHardeningLockScopingAndCli(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_ultrasonic_hardening_")
        self.alsa_lock = os.path.join(self.tmpdir, "alsa_pcm0c8.lock")
        self.inst_lock = os.path.join(self.tmpdir, "ultrasonic_modem.lock")
        self.report_path = os.path.join(self.tmpdir, "hf_sweep_report.json")
        self.jsonl_path = os.path.join(self.tmpdir, "ultrasonic_modem.jsonl")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _is_alsa_lock_free(self) -> bool:
        from deck.lab import acoustic_probe

        fh = acoustic_probe.acquire_alsa_lock_nb(self.alsa_lock)
        if fh is None:
            return False
        acoustic_probe.release_alsa_lock(fh)
        return True

    def _make_stub_cap_tone(self, name: str = "stub_cap_tone.py") -> str:
        return _write_executable(
            os.path.join(self.tmpdir, name),
            "#!/usr/bin/env python3\n"
            "import math, signal, struct, sys, time, wave\n"
            "out = sys.argv[1]\n"
            "rate = int(sys.argv[sys.argv.index('-r') + 1])\n"
            "running = True\n"
            "def _stop(s, f):\n"
            "    global running\n"
            "    running = False\n"
            "signal.signal(signal.SIGINT, _stop)\n"
            "while running:\n"
            "    time.sleep(0.01)\n"
            "n = 8192\n"
            "vals = [int(round(0.4 * 32767 * math.sin(2*math.pi*19000*i/rate))) for i in range(n)]\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(rate)\n"
            "    wf.writeframes(struct.pack('<%dh' % len(vals), *vals))\n"
            "sys.exit(0)\n",
        )

    def test_concurrent_duplex_probe_fails_on_tinyplay_exit_1_and_marks_assumption(self) -> None:
        from deck.lab.ultrasonic_modem import STANDBY_UNSUPPORTED_RATE

        stub_cap = self._make_stub_cap_tone()
        fail_play = _write_executable(
            os.path.join(self.tmpdir, "fail_play.py"),
            "#!/usr/bin/env python3\nimport sys\nsys.exit(1)\n",
        )
        res = hf_sweep.run_concurrent_duplex_probe(
            rate=48000,
            tone_hz=19000.0,
            window_s=1.0,
            tinycap_bin=stub_cap,
            tinyplay_bin=fail_play,
            alsa_lock=self.alsa_lock,
        )
        self.assertEqual(res["status"], STANDBY_UNSUPPORTED_RATE)
        self.assertEqual(res["play_returncode"], 1)
        self.assertIn("tinyplay exited with code 1", res.get("detail", ""))

        assumptions = hf_sweep._evaluate_hardware_assumptions(
            bin_results=[],
            duplex_matrix={
                "sequential_half_duplex": {"status": "OK", "rate_hz": 48000},
                "concurrent_duplex": res,
            },
            passband={"usable": False},
        )
        self.assertEqual(
            assumptions["concurrent_tinyplay_capture_duplex"],
            "FAILED_USE_HALF_DUPLEX",
        )
        self.assertEqual(
            assumptions["codec_48khz_96khz_support"],
            "VERIFIED_PARTIAL_48000",
        )

        # Without a passing sequential probe, concurrent duplex remains unverified
        unverified_assumptions = hf_sweep._evaluate_hardware_assumptions(
            bin_results=[],
            duplex_matrix={
                "sequential_half_duplex": {
                    "status": STANDBY_UNSUPPORTED_RATE,
                    "rate_hz": 48000,
                },
                "concurrent_duplex": res,
            },
            passband={"usable": False},
        )
        self.assertEqual(
            unverified_assumptions["concurrent_tinyplay_capture_duplex"],
            "UNVERIFIED_ON_DEVICE",
        )
        self.assertEqual(
            unverified_assumptions["codec_48khz_96khz_support"],
            "UNVERIFIED_ON_DEVICE",
        )

    def test_concurrent_duplex_probe_allows_expected_sigterm_on_tinyplay(self) -> None:
        stub_cap = self._make_stub_cap_tone()
        sleep_play = _write_executable(
            os.path.join(self.tmpdir, "sleep_play.py"),
            "#!/usr/bin/env python3\nimport time\ntime.sleep(5)\n",
        )
        res = hf_sweep.run_concurrent_duplex_probe(
            rate=48000,
            tone_hz=19000.0,
            window_s=1.0,
            tinycap_bin=stub_cap,
            tinyplay_bin=sleep_play,
            alsa_lock=self.alsa_lock,
        )
        self.assertEqual(res["status"], "OK")
        self.assertEqual(res["play_returncode"], -15)

    def test_alsa_lock_free_during_wav_and_dsp_in_hf_sweep_and_modem(self) -> None:
        from unittest import mock
        from deck.lab import acoustic_probe

        stub_cap = self._make_stub_cap_tone()
        stub_play_ok = _write_executable(
            os.path.join(self.tmpdir, "stub_play_ok.py"),
            "#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n",
        )
        lock_states: dict[str, list[bool]] = {
            "generate_stimulus_wav": [],
            "read_wav_pcm16": [],
            "analyze_tone_response": [],
            "modulate_packet": [],
            "demodulate_wav": [],
        }

        orig_gen = acoustic_probe.generate_stimulus_wav
        orig_read = acoustic_probe.read_wav_pcm16
        orig_tone = hf_sweep.analyze_tone_response
        orig_mod = modem.modulate_packet
        orig_demod = modem.demodulate_wav

        def wrap(name, fn):
            def _inner(*args, **kwargs):
                lock_states[name].append(self._is_alsa_lock_free())
                return fn(*args, **kwargs)
            return _inner

        payload = b"LOCK-SCOPE-CHECK"
        wav_fixture = os.path.join(self.tmpdir, "pkt_fixture.wav")
        mod_fix = modem.modulate_packet(
            payload,
            modulation=modem.MOD_BFSK,
            fec=modem.FEC_HAMMING74,
            carriers_hz=(19000.0, 20000.0),
            sample_rate=48000,
        )
        modem.write_pcm16_wav(wav_fixture, mod_fix["samples"], 48000)
        stub_cap_pkt = _write_executable(
            os.path.join(self.tmpdir, "stub_cap_pkt.py"),
            "#!/usr/bin/env python3\n"
            "import shutil, sys\n"
            f"shutil.copyfile({wav_fixture!r}, sys.argv[1])\n"
            "sys.exit(0)\n",
        )

        with (
            mock.patch.object(
                acoustic_probe,
                "generate_stimulus_wav",
                side_effect=wrap("generate_stimulus_wav", orig_gen),
            ),
            mock.patch.object(
                acoustic_probe,
                "read_wav_pcm16",
                side_effect=wrap("read_wav_pcm16", orig_read),
            ),
            mock.patch.object(
                hf_sweep,
                "analyze_tone_response",
                side_effect=wrap("analyze_tone_response", orig_tone),
            ),
            mock.patch.object(
                modem,
                "modulate_packet",
                side_effect=wrap("modulate_packet", orig_mod),
            ),
            mock.patch.object(
                modem,
                "demodulate_wav",
                side_effect=wrap("demodulate_wav", orig_demod),
            ),
        ):
            seq_res = hf_sweep.run_sequential_half_duplex_probe(
                rate=48000,
                tone_hz=19000.0,
                window_s=1.0,
                tinycap_bin=stub_cap,
                tinyplay_bin=stub_play_ok,
                alsa_lock=self.alsa_lock,
            )
            self.assertEqual(seq_res["status"], "OK")

            conc_res = hf_sweep.run_concurrent_duplex_probe(
                rate=48000,
                tone_hz=19000.0,
                window_s=1.0,
                tinycap_bin=stub_cap,
                tinyplay_bin=stub_play_ok,
                alsa_lock=self.alsa_lock,
            )
            self.assertEqual(conc_res["status"], "OK")

            tx_res = modem.transmit_packet(
                payload,
                tinyplay_bin=stub_play_ok,
                alsa_lock=self.alsa_lock,
                lock_file=self.inst_lock,
                jsonl_path=self.jsonl_path,
                env={ENV_OPT_IN: "1"},
            )
            self.assertEqual(tx_res["status"], "OK")

            rx_res = modem.receive_packet(
                window_s=1.0,
                tinycap_bin=stub_cap_pkt,
                alsa_lock=self.alsa_lock,
                lock_file=self.inst_lock,
                jsonl_path=self.jsonl_path,
                env={ENV_OPT_IN: "1"},
            )
            self.assertEqual(rx_res["status"], "OK")
            self.assertTrue(rx_res["decoded"])

        for stage_name, states in lock_states.items():
            self.assertTrue(states, f"Expected {stage_name} to be invoked")
            self.assertTrue(
                all(states),
                f"ALSA_LOCK was held during {stage_name}: {states}",
            )

    def test_transmit_packet_rejects_overlong_bursts_before_acquiring_alsa_lock(self) -> None:
        from unittest import mock
        from deck.lab import acoustic_probe

        stub_play = _write_executable(
            os.path.join(self.tmpdir, "stub_play.py"),
            "#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n",
        )

        # Case 1: 32-byte BFSK at 500 Hz spacing -> 2.220 s (> 2.0 s)
        with mock.patch.object(
            acoustic_probe, "acquire_alsa_lock_nb"
        ) as mock_acquire:
            res_500 = modem.transmit_packet(
                b"A" * 32,
                modulation=modem.MOD_BFSK,
                fec=modem.FEC_HAMMING74,
                carriers_hz=(19000.0, 19500.0),
                sample_rate=48000,
                tinyplay_bin=stub_play,
                alsa_lock=self.alsa_lock,
                lock_file=self.inst_lock,
                jsonl_path=self.jsonl_path,
                env={ENV_OPT_IN: "1"},
            )
            self.assertEqual(res_500["status"], "ERROR")
            self.assertEqual(res_500["reason"], "PAYLOAD_TOO_LONG")
            self.assertAlmostEqual(res_500["duration_s"], 2.22, places=3)
            mock_acquire.assert_not_called()

        # Case 2: 255-byte BFSK rep3 at 500 Hz spacing -> 25.148 s (> 2.0 s)
        with mock.patch.object(
            acoustic_probe, "acquire_alsa_lock_nb"
        ) as mock_acquire:
            res_255 = modem.transmit_packet(
                b"B" * 255,
                modulation=modem.MOD_BFSK,
                fec=modem.FEC_REP3,
                carriers_hz=(19000.0, 19500.0),
                sample_rate=48000,
                tinyplay_bin=stub_play,
                alsa_lock=self.alsa_lock,
                lock_file=self.inst_lock,
                jsonl_path=self.jsonl_path,
                env={ENV_OPT_IN: "1"},
            )
            self.assertEqual(res_255["status"], "ERROR")
            self.assertEqual(res_255["reason"], "PAYLOAD_TOO_LONG")
            self.assertAlmostEqual(res_255["duration_s"], 25.148, places=3)
            mock_acquire.assert_not_called()

    def test_find_preamble_candidates_fine_search_has_zero_origin_jumps(self) -> None:
        from unittest import mock

        carriers = (19000.0, 20000.0)
        mod = modem.modulate_packet(
            b"PREAMBLE-TIMING",
            modulation=modem.MOD_BFSK,
            fec=modem.FEC_HAMMING74,
            carriers_hz=carriers,
            sample_rate=48000,
            lead_silence_s=0.031,  # non-aligned offset
            tail_silence_s=0.02,
        )
        n_sym = mod["samples_per_symbol"]
        window = modem._hann_window(n_sym)
        step = max(1, n_sym // 4)
        fine_radius = max(1, step // 4)
        coarse_count = len(range(-step, step + 1, fine_radius))
        fine_count = 2 * fine_radius + 1

        evaluated_positions: list[int] = []
        orig_score = modem._barker_score_at

        def tracing_score(samples, pos, *args, **kwargs):
            evaluated_positions.append(pos)
            return orig_score(samples, pos, *args, **kwargs)

        with mock.patch.object(modem, "_barker_score_at", side_effect=tracing_score):
            cands = modem._find_preamble_candidates(
                mod["samples"],
                n_sym,
                carriers[0],
                carriers[1],
                48000.0,
                window,
                max_candidates=1,
            )

        self.assertEqual(len(cands), 1)
        self.assertEqual(len(evaluated_positions), coarse_count + fine_count)
        fine_positions = evaluated_positions[coarse_count:]
        # Every consecutive position in the fine-search sweep must advance by +1 (zero origin jumps)
        diffs = [
            fine_positions[i + 1] - fine_positions[i]
            for i in range(len(fine_positions) - 1)
        ]
        self.assertEqual(diffs, [1] * (fine_count - 1))

    def test_hf_sweep_and_modem_clis_forward_card_capture_dev_and_play_dev(self) -> None:
        from unittest import mock
        from deck.lab import acoustic_probe

        # hf_sweep CLI
        hf_args = hf_sweep.parse_args(
            ["--card", "1", "--capture-dev", "4", "--play-dev", "2"]
        )
        self.assertEqual(hf_args.card, 1)
        self.assertEqual(hf_args.capture_dev, 4)
        self.assertEqual(hf_args.play_dev, 2)

        hf_captured = {}

        def fake_hf_sweep(**kwargs):
            hf_captured.update(kwargs)
            return {"status": "STANDBY"}

        with (
            mock.patch.object(hf_sweep, "run_hf_sweep", side_effect=fake_hf_sweep),
            mock.patch.object(acoustic_probe, "install_signal_handlers"),
        ):
            rc = hf_sweep.main(
                ["--card", "1", "--capture-dev", "4", "--play-dev", "2"]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(hf_captured["card"], 1)
        self.assertEqual(hf_captured["capture_dev"], 4)
        self.assertEqual(hf_captured["play_dev"], 2)

        # modem CLI: tx
        tx_captured = {}

        def fake_tx(payload, **kwargs):
            tx_captured["payload"] = payload
            tx_captured.update(kwargs)
            return {"status": "STANDBY"}

        with (
            mock.patch.object(modem, "transmit_packet", side_effect=fake_tx),
            mock.patch.object(acoustic_probe, "install_signal_handlers"),
        ):
            rc_tx = modem.main(
                ["tx", "--card", "2", "--capture-dev", "7", "--play-dev", "3", "--text", "HI"]
            )
        self.assertEqual(rc_tx, 0)
        self.assertEqual(tx_captured["card"], 2)
        self.assertEqual(tx_captured["play_dev"], 3)

        # modem CLI: rx
        rx_captured = {}

        def fake_rx(**kwargs):
            rx_captured.update(kwargs)
            return {"status": "STANDBY"}

        with (
            mock.patch.object(modem, "receive_packet", side_effect=fake_rx),
            mock.patch.object(acoustic_probe, "install_signal_handlers"),
        ):
            rc_rx = modem.main(
                ["rx", "--card", "2", "--capture-dev", "7", "--play-dev", "3"]
            )
        self.assertEqual(rc_rx, 0)
        self.assertEqual(rx_captured["card"], 2)
        self.assertEqual(rx_captured["capture_dev"], 7)

    def test_hf_sweep_probes_wait_for_slow_tinycap_clean_ready_and_yield_on_stop(self) -> None:
        import threading
        import time
        from deck.lab import acoustic_probe
        from deck.lab.ultrasonic_modem import STANDBY_UNSUPPORTED_RATE

        ready_log = os.path.join(self.tmpdir, "ready_paths.txt")
        play_ran_flag = os.path.join(self.tmpdir, "play_ran.txt")

        slow_cap = _write_executable(
            os.path.join(self.tmpdir, "slow_hf_cap.py"),
            "#!/usr/bin/env python3\n"
            "import math, signal, struct, sys, time, wave\n"
            "out = sys.argv[1]\n"
            "rate = int(sys.argv[sys.argv.index('-r') + 1])\n"
            "time.sleep(0.25)\n"
            "running = True\n"
            "def _stop(s, f):\n"
            "    global running\n"
            "    running = False\n"
            "signal.signal(signal.SIGINT, _stop)\n"
            "ready_path = out + '.ready'\n"
            "with open(ready_path, 'w') as rf:\n"
            "    rf.write('ready')\n"
            f"with open({ready_log!r}, 'a') as lf:\n"
            "    lf.write(ready_path + '\\n')\n"
            "t_ready = time.monotonic()\n"
            "while running:\n"
            "    time.sleep(0.01)\n"
            "elapsed = time.monotonic() - t_ready\n"
            "n = max(1, int(round(rate * elapsed)))\n"
            "vals = [int(round(0.4 * 32767 * math.sin(2*math.pi*19000*i/rate))) for i in range(n)]\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(rate)\n"
            "    wf.writeframes(struct.pack('<%dh' % len(vals), *vals))\n"
            "sys.exit(0)\n",
        )
        ok_play = _write_executable(
            os.path.join(self.tmpdir, "ok_hf_play.py"),
            "#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n",
        )
        tracking_play = _write_executable(
            os.path.join(self.tmpdir, "tracking_hf_play.py"),
            "#!/usr/bin/env python3\n"
            f"with open({play_ran_flag!r}, 'w') as fh:\n"
            "    fh.write('ran')\n",
        )
        silent_cap = _write_executable(
            os.path.join(self.tmpdir, "silent_hf_cap.py"),
            "#!/usr/bin/env python3\nimport time\ntime.sleep(5)\n",
        )
        early_exit_cap = _write_executable(
            os.path.join(self.tmpdir, "early_exit_hf_cap.py"),
            "#!/usr/bin/env python3\nimport sys\nsys.exit(2)\n",
        )

        # 1. Slow tinycap startup succeeds with full ~1.0s capture in both modes and cleans .ready
        acoustic_probe.reset_stop_flag()
        seq_res = hf_sweep.run_sequential_half_duplex_probe(
            rate=48000,
            tone_hz=19000.0,
            window_s=1.0,
            tinycap_bin=slow_cap,
            tinyplay_bin=ok_play,
            alsa_lock=self.alsa_lock,
        )
        self.assertEqual(seq_res["status"], "OK")
        self.assertGreaterEqual(seq_res["n_frames"], int(48000 * 0.9))

        conc_res = hf_sweep.run_concurrent_duplex_probe(
            rate=48000,
            tone_hz=19000.0,
            window_s=1.0,
            tinycap_bin=slow_cap,
            tinyplay_bin=ok_play,
            alsa_lock=self.alsa_lock,
        )
        self.assertEqual(conc_res["status"], "OK")
        self.assertGreaterEqual(conc_res["n_frames"], int(48000 * 0.9))

        with open(ready_log, "r") as lf:
            recorded_ready_paths = [line.strip() for line in lf if line.strip()]
        self.assertEqual(len(recorded_ready_paths), 2)
        for rp in recorded_ready_paths:
            self.assertFalse(os.path.exists(rp), f".ready marker leaked: {rp}")

        # 2. Stop signal interrupts startup wait quickly in sequential mode
        timer_seq = threading.Timer(0.1, acoustic_probe._handle_stop_signal, args=(15, None))
        timer_seq.start()
        t0 = time.monotonic()
        try:
            seq_yield = hf_sweep.run_sequential_half_duplex_probe(
                rate=48000,
                tone_hz=19000.0,
                window_s=1.5,
                tinycap_bin=silent_cap,
                tinyplay_bin=ok_play,
                alsa_lock=self.alsa_lock,
            )
        finally:
            timer_seq.cancel()
            acoustic_probe.reset_stop_flag()
        self.assertEqual(seq_yield["status"], STANDBY_ALSA_BUSY)
        self.assertLess(time.monotonic() - t0, 0.8)

        # 3. Stop signal interrupts startup wait quickly in concurrent mode without spawning tinyplay
        timer_conc = threading.Timer(0.1, acoustic_probe._handle_stop_signal, args=(15, None))
        timer_conc.start()
        t1 = time.monotonic()
        try:
            conc_yield = hf_sweep.run_concurrent_duplex_probe(
                rate=48000,
                tone_hz=19000.0,
                window_s=1.5,
                tinycap_bin=silent_cap,
                tinyplay_bin=tracking_play,
                alsa_lock=self.alsa_lock,
            )
        finally:
            timer_conc.cancel()
            acoustic_probe.reset_stop_flag()
        self.assertEqual(conc_yield["status"], STANDBY_ALSA_BUSY)
        self.assertIsNone(conc_yield["play_returncode"])
        self.assertFalse(os.path.exists(play_ran_flag))
        self.assertLess(time.monotonic() - t1, 0.8)

        # 4. Early tinycap exit during startup wait skips tinyplay and returns STANDBY_UNSUPPORTED_RATE
        early_res = hf_sweep.run_concurrent_duplex_probe(
            rate=48000,
            tone_hz=19000.0,
            window_s=1.0,
            tinycap_bin=early_exit_cap,
            tinyplay_bin=tracking_play,
            alsa_lock=self.alsa_lock,
        )
        self.assertEqual(early_res["status"], STANDBY_UNSUPPORTED_RATE)
        self.assertEqual(early_res["capture_returncode"], 2)
        self.assertIsNone(early_res["play_returncode"])
        self.assertFalse(os.path.exists(play_ran_flag))

    def test_receive_packet_rejects_invalid_carriers_before_alsa_lock(self) -> None:
        import subprocess
        import time
        from unittest import mock
        from deck.lab import acoustic_probe

        stub_cap = self._make_stub_cap_tone("unused_rx_cap.py")
        with (
            mock.patch.object(acoustic_probe, "acquire_alsa_lock_nb") as mock_acquire,
            mock.patch.object(subprocess, "Popen") as mock_popen,
        ):
            t0 = time.monotonic()
            with self.assertRaises(ValueError):
                modem.receive_packet(
                    modulation=modem.MOD_BFSK,
                    carriers_hz=(19000.0,),  # invalid: BFSK requires 2 carriers
                    sample_rate=48000,
                    window_s=1.0,
                    tinycap_bin=stub_cap,
                    alsa_lock=self.alsa_lock,
                    lock_file=self.inst_lock,
                    jsonl_path=self.jsonl_path,
                    env={ENV_OPT_IN: "1"},
                )
            self.assertLess(time.monotonic() - t0, 0.5)
            mock_acquire.assert_not_called()
            mock_popen.assert_not_called()

            with self.assertRaises(ValueError):
                modem.receive_packet(
                    modulation=modem.MOD_BFSK,
                    carriers_hz=(19000.0, 25000.0),  # invalid: above Nyquist for 48 kHz
                    sample_rate=48000,
                    window_s=1.0,
                    tinycap_bin=stub_cap,
                    alsa_lock=self.alsa_lock,
                    lock_file=self.inst_lock,
                    jsonl_path=self.jsonl_path,
                    env={ENV_OPT_IN: "1"},
                )
            mock_acquire.assert_not_called()
            mock_popen.assert_not_called()

    def test_max_payload_bytes_for_window_and_tx_rx_alignment_all_modes(self) -> None:
        from unittest import mock
        from deck.lab import acoustic_probe

        stub_play = _write_executable(
            os.path.join(self.tmpdir, "align_play.py"),
            "#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n",
        )
        stub_cap = _write_executable(
            os.path.join(self.tmpdir, "align_cap.py"),
            "#!/usr/bin/env python3\n"
            "import struct, sys, wave\n"
            "out = sys.argv[1]\n"
            "rate = int(sys.argv[sys.argv.index('-r') + 1])\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(rate)\n"
            "    wf.writeframes(struct.pack('<4h', 10, -10, 10, -10))\n"
            "sys.exit(0)\n",
        )

        expected_2s = {
            (modem.MOD_BFSK, modem.FEC_HAMMING74): 63,
            (modem.MOD_4FSK, modem.FEC_HAMMING74): 62,
            (modem.MOD_BFSK, modem.FEC_REP3): 34,
            (modem.MOD_4FSK, modem.FEC_REP3): 33,
        }

        for (mod_name, fec_name), expected_max_2s in expected_2s.items():
            # Verify exact boundary at window_s=2.0
            limit_2s = modem.max_payload_bytes_for_window(
                modulation=mod_name,
                fec=fec_name,
                sample_rate=48000,
                window_s=2.0,
            )
            self.assertEqual(limit_2s, expected_max_2s)
            self.assertLessEqual(
                modem.estimate_packet_duration_s(
                    limit_2s, modulation=mod_name, fec=fec_name, sample_rate=48000
                ),
                2.0,
            )
            self.assertGreater(
                modem.estimate_packet_duration_s(
                    limit_2s + 1, modulation=mod_name, fec=fec_name, sample_rate=48000
                ),
                2.0,
            )

            # Verify TX/RX alignment across clamped and in-range windows
            for req_win, clamped_win in ((0.5, 1.0), (1.5, 1.5), (5.0, 2.0)):
                expected_limit = modem.max_payload_bytes_for_window(
                    modulation=mod_name,
                    fec=fec_name,
                    sample_rate=48000,
                    window_s=clamped_win,
                )
                self.assertLessEqual(
                    modem.estimate_packet_duration_s(
                        expected_limit, modulation=mod_name, fec=fec_name, sample_rate=48000
                    ),
                    clamped_win,
                )
                self.assertGreater(
                    modem.estimate_packet_duration_s(
                        expected_limit + 1, modulation=mod_name, fec=fec_name, sample_rate=48000
                    ),
                    clamped_win,
                )

                # TX with exact limit succeeds
                tx_ok = modem.transmit_packet(
                    b"X" * expected_limit,
                    modulation=mod_name,
                    fec=fec_name,
                    sample_rate=48000,
                    window_s=req_win,
                    tinyplay_bin=stub_play,
                    alsa_lock=self.alsa_lock,
                    lock_file=self.inst_lock,
                    jsonl_path=self.jsonl_path,
                    env={ENV_OPT_IN: "1"},
                )
                self.assertEqual(tx_ok["status"], "OK")
                self.assertEqual(tx_ok["max_payload_bytes"], expected_limit)
                self.assertEqual(tx_ok["window_s"], clamped_win)

                # TX with limit + 1 fails before acquiring ALSA lock
                with mock.patch.object(
                    acoustic_probe, "acquire_alsa_lock_nb"
                ) as mock_acquire:
                    tx_err = modem.transmit_packet(
                        b"X" * (expected_limit + 1),
                        modulation=mod_name,
                        fec=fec_name,
                        sample_rate=48000,
                        window_s=req_win,
                        tinyplay_bin=stub_play,
                        alsa_lock=self.alsa_lock,
                        lock_file=self.inst_lock,
                        jsonl_path=self.jsonl_path,
                        env={ENV_OPT_IN: "1"},
                    )
                self.assertEqual(tx_err["status"], "ERROR")
                self.assertEqual(tx_err["reason"], "PAYLOAD_TOO_LONG")
                self.assertEqual(tx_err["max_payload_bytes"], expected_limit)
                self.assertEqual(tx_err["max_window_s"], clamped_win)
                mock_acquire.assert_not_called()

                # RX reports identical max_payload_bytes and clamped window_s
                rx_res = modem.receive_packet(
                    modulation=mod_name,
                    fec=fec_name,
                    sample_rate=48000,
                    window_s=req_win,
                    tinycap_bin=stub_cap,
                    alsa_lock=self.alsa_lock,
                    lock_file=self.inst_lock,
                    jsonl_path=self.jsonl_path,
                    env={ENV_OPT_IN: "1"},
                )
                self.assertEqual(rx_res["window_s"], clamped_win)
                self.assertEqual(rx_res["max_payload_bytes"], expected_limit)

        # Tiny window below header overhead returns 0
        self.assertEqual(
            modem.max_payload_bytes_for_window(
                modulation=modem.MOD_BFSK,
                fec=modem.FEC_HAMMING74,
                sample_rate=48000,
                window_s=0.05,
            ),
            0,
        )

    def test_tx_cli_parses_and_forwards_window_flag(self) -> None:
        from unittest import mock
        from deck.lab import acoustic_probe

        args = modem.parse_args(["tx", "--window", "1.5", "--text", "HI"])
        self.assertEqual(args.window, 1.5)

        captured = {}

        def fake_tx(payload, **kwargs):
            captured["payload"] = payload
            captured.update(kwargs)
            return {"status": "STANDBY"}

        with (
            mock.patch.object(modem, "transmit_packet", side_effect=fake_tx),
            mock.patch.object(acoustic_probe, "install_signal_handlers"),
        ):
            rc = modem.main(["tx", "--window", "1.5", "--text", "HI"])
        self.assertEqual(rc, 0)
        self.assertEqual(captured["window_s"], 1.5)

    def test_rate_mismatch_48k_wav_for_96k_request_rejected_in_probes_sweep_and_rx(self) -> None:
        stub_play = _write_executable(
            os.path.join(self.tmpdir, "rate_mismatch_play.py"),
            "#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n",
        )
        # Stub tinycap that always writes a 48 kHz WAV regardless of requested -r rate
        stub_cap_always_48k = _write_executable(
            os.path.join(self.tmpdir, "stub_cap_always_48k.py"),
            "#!/usr/bin/env python3\n"
            "import math, random, signal, struct, sys, time, wave\n"
            "out = sys.argv[1]\n"
            "actual_rate = 48000\n"
            "running = True\n"
            "def _stop(s, f):\n"
            "    global running\n"
            "    running = False\n"
            "signal.signal(signal.SIGINT, _stop)\n"
            "with open(out + '.ready', 'w') as rf:\n"
            "    rf.write('ready')\n"
            "while running:\n"
            "    time.sleep(0.01)\n"
            "n = 16384\n"
            "rng = random.Random(19)\n"
            "vals = [int(round(32767 * max(-0.99, min(0.99, "
            "0.4 * math.sin(2*math.pi*19000*i/actual_rate) + "
            "0.4 * math.sin(2*math.pi*20000*i/actual_rate) + "
            "rng.gauss(0, 0.002))))) for i in range(n)]\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(actual_rate)\n"
            "    wf.writeframes(struct.pack('<%dh' % len(vals), *vals))\n"
            "sys.exit(0)\n",
        )

        # 1. Sequential half-duplex probe requesting 96 kHz gets 48 kHz WAV -> STANDBY_UNSUPPORTED_RATE
        seq_96 = hf_sweep.run_sequential_half_duplex_probe(
            rate=96000,
            tone_hz=19000.0,
            window_s=1.0,
            tinycap_bin=stub_cap_always_48k,
            tinyplay_bin=stub_play,
            alsa_lock=self.alsa_lock,
        )
        self.assertEqual(seq_96["status"], STANDBY_UNSUPPORTED_RATE)
        self.assertEqual(seq_96["rate_hz"], 96000)
        self.assertEqual(seq_96["captured_sample_rate_hz"], 48000)
        self.assertIn("96000", seq_96.get("detail", ""))
        self.assertIn("48000", seq_96.get("detail", ""))

        # 2. Concurrent duplex probe requesting 96 kHz gets 48 kHz WAV -> STANDBY_UNSUPPORTED_RATE
        conc_96 = hf_sweep.run_concurrent_duplex_probe(
            rate=96000,
            tone_hz=19000.0,
            window_s=1.0,
            tinycap_bin=stub_cap_always_48k,
            tinyplay_bin=stub_play,
            alsa_lock=self.alsa_lock,
        )
        self.assertEqual(conc_96["status"], STANDBY_UNSUPPORTED_RATE)
        self.assertEqual(conc_96["rate_hz"], 96000)
        self.assertEqual(conc_96["captured_sample_rate_hz"], 48000)
        self.assertIsNone(conc_96["metrics"])
        self.assertIn("96000", conc_96.get("detail", ""))
        self.assertIn("48000", conc_96.get("detail", ""))

        # 3. Full HF sweep at (48000, 96000) must NOT certify VERIFIED_48K_96K
        sweep_res = hf_sweep.run_hf_sweep(
            rates=(48000, 96000),
            freqs_hz=(19000.0, 20000.0),
            window_s=1.0,
            tinycap_bin=stub_cap_always_48k,
            tinyplay_bin=stub_play,
            alsa_lock=self.alsa_lock,
            lock_file=self.inst_lock,
            report_path=self.report_path,
            jsonl_path=self.jsonl_path,
            env={ENV_OPT_IN: "1"},
        )
        self.assertEqual(
            sweep_res["unverified_hardware_assumptions"]["codec_48khz_96khz_support"],
            "VERIFIED_PARTIAL_48000",
        )
        self.assertEqual(
            sweep_res["duplex_probe"]["per_rate"]["96000"]["sequential_half_duplex"]["status"],
            STANDBY_UNSUPPORTED_RATE,
        )
        self.assertEqual(
            sweep_res["duplex_probe"]["per_rate"]["96000"]["sequential_half_duplex"][
                "captured_sample_rate_hz"
            ],
            48000,
        )
        self.assertIsNone(
            sweep_res["duplex_probe"]["per_rate"]["96000"]["concurrent_duplex"]
        )

        # 4. Stage 2 modem.receive_packet requesting 96 kHz gets 48 kHz WAV -> STANDBY_UNSUPPORTED_RATE
        payload = b"RATE-MISMATCH-CHECK-0001"
        wav_48k = os.path.join(self.tmpdir, "pkt_48k.wav")
        mod_48k = modem.modulate_packet(
            payload,
            modulation=modem.MOD_BFSK,
            fec=modem.FEC_HAMMING74,
            carriers_hz=(19000.0, 20000.0),
            sample_rate=48000,
        )
        modem.write_pcm16_wav(wav_48k, mod_48k["samples"], 48000)

        # Offline demodulate_wav still works directly and reports sample_rate_hz
        direct_demod = modem.demodulate_wav(
            wav_48k,
            modulation=modem.MOD_BFSK,
            fec=modem.FEC_HAMMING74,
            carriers_hz=(19000.0, 20000.0),
        )
        self.assertTrue(direct_demod["decoded"])
        self.assertEqual(direct_demod["sample_rate_hz"], 48000)

        empty_wav = os.path.join(self.tmpdir, "empty_48k.wav")
        modem.write_pcm16_wav(empty_wav, [0.0] * 16, 48000)
        empty_demod = modem.demodulate_wav(empty_wav)
        self.assertEqual(empty_demod["reason"], "EMPTY_AUDIO")
        self.assertEqual(empty_demod["sample_rate_hz"], 48000)

        stub_cap_pkt_48k = _write_executable(
            os.path.join(self.tmpdir, "stub_cap_pkt_48k.py"),
            "#!/usr/bin/env python3\n"
            "import shutil, sys\n"
            f"shutil.copyfile({wav_48k!r}, sys.argv[1])\n"
            "sys.exit(0)\n",
        )
        rx_jsonl = os.path.join(self.tmpdir, "rx_mismatch.jsonl")
        rx_96 = modem.receive_packet(
            modulation=modem.MOD_BFSK,
            fec=modem.FEC_HAMMING74,
            carriers_hz=(19000.0, 20000.0),
            sample_rate=96000,
            window_s=1.0,
            tinycap_bin=stub_cap_pkt_48k,
            alsa_lock=self.alsa_lock,
            lock_file=self.inst_lock,
            jsonl_path=rx_jsonl,
            env={ENV_OPT_IN: "1"},
        )
        self.assertEqual(rx_96["status"], STANDBY_UNSUPPORTED_RATE)
        self.assertTrue(rx_96["standby"])
        self.assertEqual(rx_96["reason"], STANDBY_UNSUPPORTED_RATE)
        self.assertEqual(rx_96["sample_rate_hz"], 96000)
        self.assertEqual(rx_96["captured_sample_rate_hz"], 48000)
        self.assertIn("96000", rx_96.get("detail", ""))
        self.assertIn("48000", rx_96.get("detail", ""))
        self.assertFalse(os.path.exists(rx_jsonl))

    def test_concurrent_32_frame_null_metrics_rejected_and_assumptions_hardened(self) -> None:
        stub_play = _write_executable(
            os.path.join(self.tmpdir, "short_play.py"),
            "#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n",
        )
        # Writes 32 non-zero frames (< 64 frames required by compute_psd -> analyze_tone_response returns None)
        stub_cap_32 = _write_executable(
            os.path.join(self.tmpdir, "stub_cap_32frames.py"),
            "#!/usr/bin/env python3\n"
            "import math, signal, struct, sys, time, wave\n"
            "out = sys.argv[1]\n"
            "rate = int(sys.argv[sys.argv.index('-r') + 1])\n"
            "running = True\n"
            "def _stop(s, f):\n"
            "    global running\n"
            "    running = False\n"
            "signal.signal(signal.SIGINT, _stop)\n"
            "with open(out + '.ready', 'w') as rf:\n"
            "    rf.write('ready')\n"
            "while running:\n"
            "    time.sleep(0.01)\n"
            "n = 32\n"
            "vals = [int(round(0.4 * 32767 * math.sin(2*math.pi*19000*i/rate))) or 1 for i in range(n)]\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(rate)\n"
            "    wf.writeframes(struct.pack('<%dh' % len(vals), *vals))\n"
            "sys.exit(0)\n",
        )

        # 1. Concurrent probe on 32-frame capture must return STANDBY_UNSUPPORTED_RATE, not OK
        conc_res = hf_sweep.run_concurrent_duplex_probe(
            rate=48000,
            tone_hz=19000.0,
            window_s=1.0,
            tinycap_bin=stub_cap_32,
            tinyplay_bin=stub_play,
            alsa_lock=self.alsa_lock,
        )
        self.assertEqual(conc_res["status"], STANDBY_UNSUPPORTED_RATE)
        self.assertEqual(conc_res["captured_sample_rate_hz"], 48000)
        self.assertEqual(conc_res["n_frames"], 32)
        self.assertIsNone(conc_res["metrics"])
        self.assertIn("tone metrics", conc_res.get("detail", ""))

        # 2. Full sweep where sequential passes at 48 kHz and concurrent yields 32 frames (metrics=None)
        # must NOT certify VERIFIED_CONCURRENT_OK and must fall back to FAILED_USE_HALF_DUPLEX.
        sweep_res = hf_sweep.run_hf_sweep(
            rates=(48000,),
            freqs_hz=(19000.0, 20000.0),
            window_s=1.0,
            tinycap_bin=stub_cap_32,
            tinyplay_bin=stub_play,
            alsa_lock=self.alsa_lock,
            lock_file=self.inst_lock,
            report_path=self.report_path,
            jsonl_path=self.jsonl_path,
            env={ENV_OPT_IN: "1"},
        )
        self.assertEqual(sweep_res["status"], STANDBY_HALF_DUPLEX_NO_LOOPBACK)
        self.assertEqual(
            sweep_res["unverified_hardware_assumptions"]["concurrent_tinyplay_capture_duplex"],
            "FAILED_USE_HALF_DUPLEX",
        )
        self.assertEqual(
            sweep_res["unverified_hardware_assumptions"]["codec_48khz_96khz_support"],
            "VERIFIED_PARTIAL_48000",
        )

        # 3. Direct _evaluate_hardware_assumptions guardrails against unverified OK dicts
        assumptions = hf_sweep._evaluate_hardware_assumptions(
            bin_results=[
                {
                    "status": "OK",
                    "rate_hz": 96000,
                    "captured_sample_rate_hz": 48000,
                    "tone_hz": 19000.0,
                    "metrics": {"snr_db": 25.0},
                }
            ],
            duplex_matrix={
                "sequential_half_duplex": {
                    "status": "OK",
                    "rate_hz": 48000,
                    "captured_sample_rate_hz": 48000,
                },
                "concurrent_duplex": {
                    "status": "OK",
                    "rate_hz": 48000,
                    "captured_sample_rate_hz": 48000,
                    "metrics": None,
                },
                "per_rate": {
                    "96000": {
                        "rate_hz": 96000,
                        "sequential_half_duplex": {
                            "status": "OK",
                            "rate_hz": 96000,
                            "captured_sample_rate_hz": 48000,
                        },
                        "concurrent_duplex": None,
                    }
                },
            },
            passband={"usable": False},
        )
        self.assertEqual(
            assumptions["codec_48khz_96khz_support"],
            "VERIFIED_PARTIAL_48000",
        )
        self.assertEqual(
            assumptions["concurrent_tinyplay_capture_duplex"],
            "UNVERIFIED_ON_DEVICE",
        )

    def test_analyze_tone_response_rejects_64_sample_white_noise_96khz(self) -> None:
        rng = random.Random(42)
        samples = [rng.uniform(-0.5, 0.5) for _ in range(64)]
        for tone_hz in (19500.0, 21000.0):
            self.assertIsNone(
                hf_sweep.analyze_tone_response(samples, 96000, tone_hz),
                f"64-sample 96 kHz white noise must be rejected at {tone_hz} Hz",
            )

    def test_analyze_tone_response_fft_resolution_boundaries(self) -> None:
        def _tone_plus_noise(fs: int, n: int, tone_hz: float) -> list[float]:
            rng = random.Random(17)
            return [
                0.4 * math.sin(2.0 * math.pi * tone_hz * i / fs) + rng.gauss(0.0, 0.005)
                for i in range(n)
            ]

        # At 48 kHz with default noise_inner_hz=200.0:
        # 512 samples -> df=93.75 Hz, mainlobe_half_bw_hz=375.0 Hz >= 200.0 -> rejected
        self.assertIsNone(
            hf_sweep.analyze_tone_response(_tone_plus_noise(48000, 512, 19000.0), 48000, 19000.0)
        )
        # 1024 samples -> df=46.875 Hz, mainlobe_half_bw_hz=187.5 Hz < 200.0 -> accepted
        m_48k_1024 = hf_sweep.analyze_tone_response(
            _tone_plus_noise(48000, 1024, 19000.0), 48000, 19000.0
        )
        self.assertIsNotNone(m_48k_1024)
        self.assertEqual(m_48k_1024["fft_size"], 1024)
        self.assertGreaterEqual(m_48k_1024["noise_bins"], hf_sweep.MIN_NOISE_BINS)
        self.assertGreater(m_48k_1024["snr_db"], 20.0)

        # Exact equality boundary (mainlobe_half_bw_hz == noise_inner_hz == 187.5 Hz) -> rejected
        self.assertIsNone(
            hf_sweep.analyze_tone_response(
                _tone_plus_noise(48000, 1024, 19000.0),
                48000,
                19000.0,
                noise_inner_hz=187.5,
                noise_outer_hz=1000.0,
            )
        )

        # At 96 kHz with default noise_inner_hz=200.0:
        # 1024 samples -> df=93.75 Hz, mainlobe_half_bw_hz=375.0 Hz >= 200.0 -> rejected
        self.assertIsNone(
            hf_sweep.analyze_tone_response(_tone_plus_noise(96000, 1024, 19500.0), 96000, 19500.0)
        )
        # 2048 samples -> df=46.875 Hz, mainlobe_half_bw_hz=187.5 Hz < 200.0 -> accepted
        m_96k_2048 = hf_sweep.analyze_tone_response(
            _tone_plus_noise(96000, 2048, 19500.0), 96000, 19500.0
        )
        self.assertIsNotNone(m_96k_2048)
        self.assertEqual(m_96k_2048["fft_size"], 2048)
        self.assertGreaterEqual(m_96k_2048["noise_bins"], hf_sweep.MIN_NOISE_BINS)
        self.assertGreater(m_96k_2048["snr_db"], 20.0)

    def test_analyze_tone_response_sideband_bounds_and_min_noise_bins(self) -> None:
        fs = 48000
        n = 1024
        rng = random.Random(23)
        samples = [
            0.4 * math.sin(2.0 * math.pi * 19000.0 * i / fs) + rng.gauss(0.0, 0.005)
            for i in range(n)
        ]

        # Invalid sideband bounds must return None
        for inner, outer in (
            (0.0, 1000.0),
            (-50.0, 1000.0),
            (200.0, 200.0),
            (200.0, 150.0),
            (float("nan"), 1000.0),
            (200.0, float("inf")),
        ):
            self.assertIsNone(
                hf_sweep.analyze_tone_response(
                    samples, fs, 19000.0, noise_inner_hz=inner, noise_outer_hz=outer
                ),
                f"Expected None for invalid sideband bounds ({inner}, {outer})",
            )

        # Degenerate custom sideband range passing resolution guard (187.5 < 200.0)
        # but spanning < MIN_NOISE_BINS FFT bins (df=46.875 Hz, width=20 Hz -> <=2 bins total)
        self.assertIsNone(
            hf_sweep.analyze_tone_response(
                samples, fs, 19000.0, noise_inner_hz=200.0, noise_outer_hz=220.0
            )
        )

        # Near-Nyquist tone where upper sideband is clipped still succeeds via lower sideband
        near_nyq_samples = [
            0.4 * math.sin(2.0 * math.pi * 23500.0 * i / fs) + rng.gauss(0.0, 0.005)
            for i in range(n)
        ]
        m_nyq = hf_sweep.analyze_tone_response(near_nyq_samples, fs, 23500.0)
        self.assertIsNotNone(m_nyq)
        self.assertGreaterEqual(m_nyq["noise_bins"], 16)

    def test_stage1_sweep_rejects_64_sample_white_noise_96khz(self) -> None:
        stub_play = _write_executable(
            os.path.join(self.tmpdir, "stub_play_64wn.py"),
            "#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n",
        )
        stub_cap_64_wn = _write_executable(
            os.path.join(self.tmpdir, "stub_cap_64_wn.py"),
            "#!/usr/bin/env python3\n"
            "import random, signal, struct, sys, time, wave\n"
            "out = sys.argv[1]\n"
            "rate = int(sys.argv[sys.argv.index('-r') + 1])\n"
            "running = True\n"
            "def _stop(s, f):\n"
            "    global running\n"
            "    running = False\n"
            "signal.signal(signal.SIGINT, _stop)\n"
            "with open(out + '.ready', 'w') as rf:\n"
            "    rf.write('ready')\n"
            "while running:\n"
            "    time.sleep(0.01)\n"
            "rng = random.Random(42)\n"
            "vals = [int(round(32767 * rng.uniform(-0.5, 0.5))) or 1 for _ in range(64)]\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(rate)\n"
            "    wf.writeframes(struct.pack('<%dh' % len(vals), *vals))\n"
            "sys.exit(0)\n",
        )

        bin_results = []
        for tone_hz in (19500.0, 21000.0):
            res = hf_sweep.run_concurrent_duplex_probe(
                rate=96000,
                tone_hz=tone_hz,
                window_s=1.0,
                tinycap_bin=stub_cap_64_wn,
                tinyplay_bin=stub_play,
                alsa_lock=self.alsa_lock,
            )
            self.assertEqual(res["status"], STANDBY_UNSUPPORTED_RATE)
            self.assertEqual(res["n_frames"], 64)
            self.assertIsNone(res["metrics"])
            self.assertIn("tone metrics", res.get("detail", ""))
            bin_results.append(res)

        passband = hf_sweep.select_passband_carriers(bin_results)
        self.assertFalse(passband["usable"])
        self.assertEqual(passband["usable_bins"], [])
        self.assertEqual(passband["recommended_bfsk_hz"], [])

        gates = hf_sweep.evaluate_stage1_graduation_gates(
            passband, {"sequential_half_duplex": {"status": "OK"}}
        )
        self.assertEqual(gates["stage_1_passband_above_18khz"]["status"], "FAIL")

        sweep_res = hf_sweep.run_hf_sweep(
            rates=(96000,),
            freqs_hz=(19500.0, 21000.0),
            window_s=1.0,
            tinycap_bin=stub_cap_64_wn,
            tinyplay_bin=stub_play,
            alsa_lock=self.alsa_lock,
            lock_file=self.inst_lock,
            report_path=self.report_path,
            jsonl_path=self.jsonl_path,
            env={ENV_OPT_IN: "1"},
        )
        self.assertEqual(sweep_res["status"], STANDBY_HALF_DUPLEX_NO_LOOPBACK)
        self.assertFalse(sweep_res["passband"]["usable"])
        self.assertEqual(sweep_res["passband"]["usable_bins"], [])
        self.assertEqual(
            sweep_res["graduation_gates"]["stage_1_passband_above_18khz"]["status"],
            "FAIL",
        )
        self.assertEqual(
            sweep_res["unverified_hardware_assumptions"]["concurrent_tinyplay_capture_duplex"],
            "FAILED_USE_HALF_DUPLEX",
        )


class TestPerRatePassbandAndAutoLoad(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_per_rate_test_")
        self.alsa_lock = os.path.join(self.tmpdir, "alsa_pcm0c8.lock")
        self.inst_lock = os.path.join(self.tmpdir, "ultrasonic_modem.lock")
        self.jsonl_path = os.path.join(self.tmpdir, "ultrasonic_modem.jsonl")
        self.sentinel = os.path.join(self.tmpdir, "spawned.sentinel")
        self.sentinel_bin = _write_executable(
            os.path.join(self.tmpdir, "sentinel_audio.py"),
            "#!/usr/bin/env python3\n"
            f"with open({self.sentinel!r}, 'w') as fh:\n"
            "    fh.write('spawned')\n",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_select_passband_carriers_rejects_cross_rate_false_pass_and_fails_gate(self) -> None:
        bins = [
            {"status": "OK", "rate_hz": 48000, "tone_hz": 19000.0, "metrics": {"snr_db": 25.0}},
            {"status": "OK", "rate_hz": 48000, "tone_hz": 20000.0, "metrics": {"snr_db": 4.0}},
            {"status": "OK", "rate_hz": 96000, "tone_hz": 19000.0, "metrics": {"snr_db": 3.0}},
            {"status": "OK", "rate_hz": 96000, "tone_hz": 20000.0, "metrics": {"snr_db": 26.0}},
        ]
        pb = hf_sweep.select_passband_carriers(bins)
        self.assertFalse(pb["usable"])
        self.assertIsNone(pb["recommended_sample_rate_hz"])
        self.assertEqual(pb["recommended_bfsk_hz"], [])
        self.assertEqual(pb["recommended_4fsk_hz"], [])
        self.assertEqual(pb["usable_bins"], [])
        self.assertIn("48000", pb["per_rate"])
        self.assertIn("96000", pb["per_rate"])
        self.assertFalse(pb["per_rate"]["48000"]["usable"])
        self.assertFalse(pb["per_rate"]["96000"]["usable"])
        self.assertEqual(len(pb["per_rate"]["48000"]["usable_bins"]), 1)
        self.assertEqual(len(pb["per_rate"]["96000"]["usable_bins"]), 1)

        gates = hf_sweep.evaluate_stage1_graduation_gates(
            pb, {"sequential_half_duplex": {"status": "OK"}}
        )
        self.assertEqual(gates["stage_1_passband_above_18khz"]["status"], "FAIL")

    def test_select_passband_carriers_picks_96khz_only_winning_rate_and_metrics_fallback(self) -> None:
        bins = [
            {"status": "OK", "rate_hz": 48000, "tone_hz": 19000.0, "metrics": {"snr_db": 3.5}},
            {"status": "OK", "rate_hz": 48000, "tone_hz": 20000.0, "metrics": {"snr_db": 2.0}},
            {"status": "OK", "rate_hz": 96000, "tone_hz": 19000.0, "metrics": {"snr_db": 24.0}},
            # Omit top-level rate_hz to exercise metrics["sample_rate_hz"] fallback
            {
                "status": "OK",
                "tone_hz": 20000.0,
                "metrics": {"snr_db": 27.0, "sample_rate_hz": 96000},
            },
        ]
        pb = hf_sweep.select_passband_carriers(bins)
        self.assertTrue(pb["usable"])
        self.assertEqual(pb["recommended_sample_rate_hz"], 96000)
        self.assertEqual(pb["recommended_bfsk_hz"], [19000.0, 20000.0])
        self.assertEqual(pb["recommended_4fsk_hz"], [])
        self.assertFalse(pb["per_rate"]["48000"]["usable"])
        self.assertTrue(pb["per_rate"]["96000"]["usable"])
        self.assertEqual(pb["per_rate"]["96000"]["recommended_bfsk_hz"], [19000.0, 20000.0])

        gates = hf_sweep.evaluate_stage1_graduation_gates(
            pb, {"sequential_half_duplex": {"status": "OK"}}
        )
        self.assertEqual(gates["stage_1_passband_above_18khz"]["status"], "PASS")

    def test_select_passband_carriers_deterministic_ranking_and_legacy_unlabeled(self) -> None:
        # 1. Prefer usable 4-FSK set over higher-SNR BFSK-only rate
        bins_4fsk_pref = [
            {"status": "OK", "rate_hz": 48000, "tone_hz": 19000.0, "metrics": {"snr_db": 15.0}},
            {"status": "OK", "rate_hz": 48000, "tone_hz": 19500.0, "metrics": {"snr_db": 15.0}},
            {"status": "OK", "rate_hz": 48000, "tone_hz": 20000.0, "metrics": {"snr_db": 16.0}},
            {"status": "OK", "rate_hz": 48000, "tone_hz": 20500.0, "metrics": {"snr_db": 16.0}},
            {"status": "OK", "rate_hz": 96000, "tone_hz": 19000.0, "metrics": {"snr_db": 35.0}},
            {"status": "OK", "rate_hz": 96000, "tone_hz": 20000.0, "metrics": {"snr_db": 35.0}},
        ]
        pb_4fsk = hf_sweep.select_passband_carriers(bins_4fsk_pref)
        self.assertEqual(pb_4fsk["recommended_sample_rate_hz"], 48000)
        self.assertEqual(len(pb_4fsk["recommended_4fsk_hz"]), 4)

        # 2. Prefer higher minimum BFSK SNR when 4-FSK availability is tied
        bins_snr_pref = [
            {"status": "OK", "rate_hz": 48000, "tone_hz": 19000.0, "metrics": {"snr_db": 18.0}},
            {"status": "OK", "rate_hz": 48000, "tone_hz": 20000.0, "metrics": {"snr_db": 30.0}},
            {"status": "OK", "rate_hz": 96000, "tone_hz": 19000.0, "metrics": {"snr_db": 24.0}},
            {"status": "OK", "rate_hz": 96000, "tone_hz": 20000.0, "metrics": {"snr_db": 26.0}},
        ]
        pb_snr = hf_sweep.select_passband_carriers(bins_snr_pref)
        self.assertEqual(pb_snr["recommended_sample_rate_hz"], 96000)

        # 3. Break ties toward lower sample rate (48 kHz over 96 kHz)
        bins_tie = [
            {"status": "OK", "rate_hz": 96000, "tone_hz": 19000.0, "metrics": {"snr_db": 25.0}},
            {"status": "OK", "rate_hz": 96000, "tone_hz": 20000.0, "metrics": {"snr_db": 25.0}},
            {"status": "OK", "rate_hz": 48000, "tone_hz": 19000.0, "metrics": {"snr_db": 25.0}},
            {"status": "OK", "rate_hz": 48000, "tone_hz": 20000.0, "metrics": {"snr_db": 25.0}},
        ]
        pb_tie = hf_sweep.select_passband_carriers(bins_tie)
        self.assertEqual(pb_tie["recommended_sample_rate_hz"], 48000)

        # 4. Legacy unlabeled bins remain backward-compatible with recommended_sample_rate_hz=None
        bins_legacy = [
            {"status": "OK", "tone_hz": 19000.0, "metrics": {"snr_db": 22.0}},
            {"status": "OK", "tone_hz": 20000.0, "metrics": {"snr_db": 24.0}},
        ]
        pb_legacy = hf_sweep.select_passband_carriers(bins_legacy)
        self.assertTrue(pb_legacy["usable"])
        self.assertIsNone(pb_legacy["recommended_sample_rate_hz"])
        self.assertEqual(pb_legacy["per_rate"], {})
        self.assertEqual(pb_legacy["recommended_bfsk_hz"], [19000.0, 20000.0])

    def test_stage2_auto_loads_96khz_profile_and_rejects_unusable_explicit_48khz_zero_spawns(self) -> None:
        report_96k_only = os.path.join(self.tmpdir, "sweep_96k_only.json")
        pb_96k = hf_sweep.select_passband_carriers(
            [
                {"status": "OK", "rate_hz": 48000, "tone_hz": 19000.0, "metrics": {"snr_db": 2.0}},
                {"status": "OK", "rate_hz": 48000, "tone_hz": 20000.0, "metrics": {"snr_db": 3.0}},
                {"status": "OK", "rate_hz": 96000, "tone_hz": 19500.0, "metrics": {"snr_db": 26.0}},
                {"status": "OK", "rate_hz": 96000, "tone_hz": 20500.0, "metrics": {"snr_db": 28.0}},
            ]
        )
        with open(report_96k_only, "w", encoding="utf-8") as fh:
            json.dump({"status": "OK", "passband": pb_96k}, fh)

        # Coupled profile loader and backward-compatible load_carriers_from_sweep_report
        prof_auto = modem.load_profile_from_sweep_report(
            report_96k_only, modulation=modem.MOD_BFSK, sample_rate=None
        )
        self.assertTrue(prof_auto["usable"])
        self.assertEqual(prof_auto["sample_rate_hz"], 96000)
        self.assertEqual(prof_auto["carriers_hz"], (19500.0, 20500.0))

        prof_48k = modem.load_profile_from_sweep_report(
            report_96k_only, modulation=modem.MOD_BFSK, sample_rate=48000
        )
        self.assertFalse(prof_48k["usable"])
        self.assertEqual(prof_48k["usable_rates_hz"], [96000])
        self.assertIn("96000", prof_48k["detail"])

        self.assertEqual(
            modem.load_carriers_from_sweep_report(
                report_96k_only, modulation=modem.MOD_BFSK, sample_rate=96000
            ),
            (19500.0, 20500.0),
        )

        # 1. Stage 2 TX with sample_rate=None executes tinyplay with a 96000 Hz WAV
        tx_rate_log = os.path.join(self.tmpdir, "tx_rate.txt")
        stub_play = _write_executable(
            os.path.join(self.tmpdir, "stub_play_96k.py"),
            "#!/usr/bin/env python3\n"
            "import sys, wave\n"
            "with wave.open(sys.argv[1], 'rb') as wf:\n"
            "    rate = wf.getframerate()\n"
            f"with open({tx_rate_log!r}, 'w') as fh:\n"
            "    fh.write(str(rate))\n"
            "sys.exit(0)\n",
        )
        payload = b"AUTO-96K-PAYLOAD"
        tx_res = modem.transmit_packet(
            payload,
            modulation=modem.MOD_BFSK,
            fec=modem.FEC_HAMMING74,
            sweep_report_path=report_96k_only,
            sample_rate=None,
            window_s=2.0,
            tinyplay_bin=stub_play,
            alsa_lock=self.alsa_lock,
            lock_file=self.inst_lock,
            jsonl_path=self.jsonl_path,
            env={ENV_OPT_IN: "1"},
        )
        self.assertEqual(tx_res["status"], "OK")
        self.assertEqual(tx_res["sample_rate_hz"], 96000)
        self.assertEqual(tx_res["carriers_hz"], [19500.0, 20500.0])
        with open(tx_rate_log, "r", encoding="utf-8") as fh:
            self.assertEqual(int(fh.read().strip()), 96000)

        # 2. Stage 2 RX with sample_rate=None executes tinycap with -r 96000 and decodes
        mod_96k = modem.modulate_packet(
            payload,
            modulation=modem.MOD_BFSK,
            fec=modem.FEC_HAMMING74,
            carriers_hz=(19500.0, 20500.0),
            sample_rate=96000,
        )
        rx_src_wav = os.path.join(self.tmpdir, "pkt_96k.wav")
        modem.write_pcm16_wav(rx_src_wav, mod_96k["samples"], 96000)
        rx_rate_log = os.path.join(self.tmpdir, "rx_rate.txt")
        stub_cap = _write_executable(
            os.path.join(self.tmpdir, "stub_cap_96k.py"),
            "#!/usr/bin/env python3\n"
            "import shutil, sys\n"
            "out = sys.argv[1]\n"
            "rate = int(sys.argv[sys.argv.index('-r') + 1])\n"
            f"with open({rx_rate_log!r}, 'w') as fh:\n"
            "    fh.write(str(rate))\n"
            f"shutil.copyfile({rx_src_wav!r}, out)\n"
            "sys.exit(0)\n",
        )
        rx_res = modem.receive_packet(
            modulation=modem.MOD_BFSK,
            fec=modem.FEC_HAMMING74,
            sweep_report_path=report_96k_only,
            sample_rate=None,
            window_s=1.0,
            tinycap_bin=stub_cap,
            alsa_lock=self.alsa_lock,
            lock_file=self.inst_lock,
            jsonl_path=self.jsonl_path,
            env={ENV_OPT_IN: "1"},
        )
        self.assertEqual(rx_res["status"], "OK")
        self.assertTrue(rx_res["decoded"])
        self.assertEqual(bytes.fromhex(rx_res["payload_hex"]), payload)
        self.assertEqual(rx_res["sample_rate_hz"], 96000)
        self.assertEqual(rx_res["carriers_hz"], [19500.0, 20500.0])
        with open(rx_rate_log, "r", encoding="utf-8") as fh:
            self.assertEqual(int(fh.read().strip()), 96000)

        # 3. Explicit sample_rate=48000 against 96 kHz-only report -> STANDBY_HF_UNUSABLE, zero spawns
        tx_48k = modem.transmit_packet(
            payload,
            modulation=modem.MOD_BFSK,
            fec=modem.FEC_HAMMING74,
            sweep_report_path=report_96k_only,
            sample_rate=48000,
            window_s=2.0,
            tinyplay_bin=self.sentinel_bin,
            alsa_lock=self.alsa_lock,
            lock_file=self.inst_lock,
            jsonl_path=self.jsonl_path,
            env={ENV_OPT_IN: "1"},
        )
        self.assertEqual(tx_48k["status"], STANDBY_HF_UNUSABLE)
        self.assertTrue(tx_48k["standby"])
        self.assertEqual(tx_48k["reason"], STANDBY_HF_UNUSABLE)
        self.assertEqual(tx_48k["usable_sample_rates_hz"], [96000])
        self.assertIn("96000", tx_48k["detail"])
        self.assertFalse(os.path.exists(self.sentinel))

        rx_48k = modem.receive_packet(
            modulation=modem.MOD_BFSK,
            fec=modem.FEC_HAMMING74,
            sweep_report_path=report_96k_only,
            sample_rate=48000,
            window_s=1.0,
            tinycap_bin=self.sentinel_bin,
            alsa_lock=self.alsa_lock,
            lock_file=self.inst_lock,
            jsonl_path=self.jsonl_path,
            env={ENV_OPT_IN: "1"},
        )
        self.assertEqual(rx_48k["status"], STANDBY_HF_UNUSABLE)
        self.assertTrue(rx_48k["standby"])
        self.assertEqual(rx_48k["reason"], STANDBY_HF_UNUSABLE)
        self.assertEqual(rx_48k["usable_sample_rates_hz"], [96000])
        self.assertIn("96000", rx_48k["detail"])
        self.assertFalse(os.path.exists(self.sentinel))

        # 4. Explicit sample_rate=48000 against dual-usable report loads per_rate["48000"] carriers
        report_dual = os.path.join(self.tmpdir, "sweep_dual.json")
        pb_dual = hf_sweep.select_passband_carriers(
            [
                {"status": "OK", "rate_hz": 48000, "tone_hz": 19000.0, "metrics": {"snr_db": 18.0}},
                {"status": "OK", "rate_hz": 48000, "tone_hz": 20000.0, "metrics": {"snr_db": 19.0}},
                {"status": "OK", "rate_hz": 96000, "tone_hz": 19500.0, "metrics": {"snr_db": 28.0}},
                {"status": "OK", "rate_hz": 96000, "tone_hz": 20500.0, "metrics": {"snr_db": 29.0}},
            ]
        )
        self.assertEqual(pb_dual["recommended_sample_rate_hz"], 96000)
        with open(report_dual, "w", encoding="utf-8") as fh:
            json.dump({"status": "OK", "passband": pb_dual}, fh)

        tx_dual_48k = modem.transmit_packet(
            payload,
            modulation=modem.MOD_BFSK,
            fec=modem.FEC_HAMMING74,
            sweep_report_path=report_dual,
            sample_rate=48000,
            window_s=2.0,
            tinyplay_bin=stub_play,
            alsa_lock=self.alsa_lock,
            lock_file=self.inst_lock,
            jsonl_path=self.jsonl_path,
            env={ENV_OPT_IN: "1"},
        )
        self.assertEqual(tx_dual_48k["status"], "OK")
        self.assertEqual(tx_dual_48k["sample_rate_hz"], 48000)
        self.assertEqual(tx_dual_48k["carriers_hz"], [19000.0, 20000.0])
        with open(tx_rate_log, "r", encoding="utf-8") as fh:
            self.assertEqual(int(fh.read().strip()), 48000)

    def test_modem_cli_rate_default_none_and_loopback_fallback(self) -> None:
        self.assertIsNone(modem.parse_args(["tx", "--text", "HI"]).rate)
        self.assertIsNone(modem.parse_args(["rx"]).rate)
        self.assertEqual(modem.parse_args(["tx", "--rate", "96000"]).rate, 96000)

        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "deck" / "lab" / "ultrasonic_modem" / "modem.py"),
                "loopback",
                "--text",
                "AUTO-RATE-CHECK",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["status"], "OK")
        self.assertEqual(data["ber"]["bit_errors"], 0)


class TestFailClosedAudioProbeAndGateValidation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_fail_closed_test_")
        self.alsa_lock = os.path.join(self.tmpdir, "alsa_pcm0c8.lock")
        self.inst_lock = os.path.join(self.tmpdir, "ultrasonic_modem.lock")
        self.jsonl_path = os.path.join(self.tmpdir, "ultrasonic_modem.jsonl")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_concurrent_duplex_fast_exiting_tinycap_returns_standby_and_not_verified(self) -> None:
        import signal
        import struct
        import wave

        play_sentinel = os.path.join(self.tmpdir, "conc_play_ran.sentinel")
        pregen_wav = os.path.join(self.tmpdir, "pregen_conc_fast.wav")
        vals = [
            int(round(0.4 * 32767 * math.sin(2.0 * math.pi * 19000.0 * i / 48000.0)))
            for i in range(8192)
        ]
        with wave.open(pregen_wav, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(48000)
            wf.writeframes(struct.pack("<%dh" % len(vals), *vals))

        fast_cap = _write_executable(
            os.path.join(self.tmpdir, "fast_cap_0.py"),
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            f"os.replace({pregen_wav!r}, sys.argv[1])\n"
            "os._exit(0)\n",
        )
        tracking_play = _write_executable(
            os.path.join(self.tmpdir, "tracking_play.py"),
            "#!/usr/bin/env python3\n"
            "import sys\n"
            f"with open({play_sentinel!r}, 'w') as fh:\n"
            "    fh.write('ran')\n"
            "sys.exit(0)\n",
        )

        from unittest import mock

        orig_wait = hf_sweep.acoustic_probe._wait_capture_ready

        def _wait_after_fast_exit(proc, cap_wav, *args, **kwargs):
            proc.wait(timeout=5.0)
            return orig_wait(proc, cap_wav, *args, **kwargs)

        with mock.patch.object(
            hf_sweep.acoustic_probe,
            "_wait_capture_ready",
            side_effect=_wait_after_fast_exit,
        ):
            conc = hf_sweep.run_concurrent_duplex_probe(
                rate=48000,
                tone_hz=19000.0,
                window_s=1.0,
                tinycap_bin=fast_cap,
                tinyplay_bin=tracking_play,
                alsa_lock=self.alsa_lock,
            )
        self.assertEqual(conc["status"], STANDBY_UNSUPPORTED_RATE)
        self.assertIsNone(conc["play_returncode"])
        self.assertIsNone(conc["metrics"])
        self.assertFalse(os.path.exists(play_sentinel))
        self.assertIn("tinyplay did not start", conc.get("detail", ""))

        assumptions = hf_sweep._evaluate_hardware_assumptions(
            bin_results=[],
            duplex_matrix={
                "sequential_half_duplex": {
                    "status": "OK",
                    "rate_hz": 48000,
                    "captured_sample_rate_hz": 48000,
                    "channels": 1,
                    "captured_channels": 1,
                },
                "concurrent_duplex": conc,
            },
            passband={"usable": False},
        )
        self.assertNotEqual(
            assumptions["concurrent_tinyplay_capture_duplex"],
            "VERIFIED_CONCURRENT_OK",
        )

        # Direct _evaluate_hardware_assumptions checks for forged OK dicts
        valid_conc = {
            "status": "OK",
            "rate_hz": 48000,
            "captured_sample_rate_hz": 48000,
            "channels": 1,
            "captured_channels": 1,
            "play_returncode": 0,
            "metrics": {"snr_db": 25.0, "sample_rate_hz": 48000},
        }
        ok_assumptions = hf_sweep._evaluate_hardware_assumptions(
            bin_results=[],
            duplex_matrix={"concurrent_duplex": valid_conc},
            passband={"usable": False},
        )
        self.assertEqual(
            ok_assumptions["concurrent_tinyplay_capture_duplex"],
            "VERIFIED_CONCURRENT_OK",
        )

        sigterm_conc = dict(valid_conc, play_returncode=-signal.SIGTERM)
        sigterm_assumptions = hf_sweep._evaluate_hardware_assumptions(
            bin_results=[],
            duplex_matrix={"concurrent_duplex": sigterm_conc},
            passband={"usable": False},
        )
        self.assertEqual(
            sigterm_assumptions["concurrent_tinyplay_capture_duplex"],
            "VERIFIED_CONCURRENT_OK",
        )

        for bad_overrides in (
            {"play_returncode": None},
            {"play_returncode": 1},
            {"captured_sample_rate_hz": 96000},
            {"captured_sample_rate_hz": None},
            {"captured_channels": 2},
            {"captured_channels": None},
            {"metrics": None},
            {"metrics": {"snr_db": float("inf"), "sample_rate_hz": 48000}},
            {"metrics": {"snr_db": float("nan"), "sample_rate_hz": 48000}},
        ):
            bad_conc = dict(valid_conc, **bad_overrides)
            bad_assumptions = hf_sweep._evaluate_hardware_assumptions(
                bin_results=[],
                duplex_matrix={"concurrent_duplex": bad_conc},
                passband={"usable": False},
            )
            self.assertNotEqual(
                bad_assumptions["concurrent_tinyplay_capture_duplex"],
                "VERIFIED_CONCURRENT_OK",
                f"Expected failure for overrides={bad_overrides!r}",
            )

    def test_evaluate_stage1_graduation_gates_enforces_duplex_format_and_measurement(self) -> None:
        valid_seq = {
            "status": "OK",
            "rate_hz": 48000,
            "captured_sample_rate_hz": 48000,
            "channels": 1,
            "captured_channels": 1,
            "clean_sigint_exit": True,
            "non_zero_frames": 16384,
        }
        valid_conc_ok = {
            "status": "OK",
            "rate_hz": 48000,
            "captured_sample_rate_hz": 48000,
            "channels": 1,
            "captured_channels": 1,
            "play_returncode": 0,
            "clean_sigint_exit": True,
            "non_zero_frames": 16384,
            "metrics": {"snr_db": 24.0, "sample_rate_hz": 48000},
        }
        valid_conc_half_duplex = {
            "status": STANDBY_UNSUPPORTED_RATE,
            "rate_hz": 48000,
            "play_returncode": 1,
        }

        # Both sequential OK and concurrent measured (OK or STANDBY_UNSUPPORTED_RATE) -> PASS
        for conc in (valid_conc_ok, valid_conc_half_duplex):
            gates = hf_sweep.evaluate_stage1_graduation_gates(
                {"usable": True},
                {"sequential_half_duplex": valid_seq, "concurrent_duplex": conc},
            )
            self.assertEqual(gates["stage_1_duplex_characterization"]["status"], "PASS")

        # Fail cases: concurrent_duplex=None, rate mismatch, channel mismatch,
        # clean_sigint_exit=False, non_zero_frames=0, unverified concurrent OK
        fail_matrices = [
            {"sequential_half_duplex": valid_seq, "concurrent_duplex": None},
            {
                "sequential_half_duplex": dict(valid_seq, captured_sample_rate_hz=16000),
                "concurrent_duplex": valid_conc_ok,
            },
            {
                "sequential_half_duplex": dict(valid_seq, captured_channels=2),
                "concurrent_duplex": valid_conc_ok,
            },
            {
                "sequential_half_duplex": dict(valid_seq, clean_sigint_exit=False),
                "concurrent_duplex": valid_conc_ok,
            },
            {
                "sequential_half_duplex": dict(valid_seq, non_zero_frames=0),
                "concurrent_duplex": valid_conc_ok,
            },
            {
                "sequential_half_duplex": valid_seq,
                "concurrent_duplex": dict(valid_conc_ok, play_returncode=None),
            },
        ]
        for matrix in fail_matrices:
            gates = hf_sweep.evaluate_stage1_graduation_gates({"usable": True}, matrix)
            self.assertEqual(
                gates["stage_1_duplex_characterization"]["status"],
                "FAIL",
                f"Expected FAIL for duplex_matrix={matrix!r}",
            )

    def test_stage1_gates_and_assumptions_reject_booleans_nonfinite_and_truthy_strings(
        self,
    ) -> None:
        valid_seq = {
            "status": "OK",
            "rate_hz": 48000,
            "captured_sample_rate_hz": 48000,
            "channels": 1,
            "captured_channels": 1,
            "clean_sigint_exit": True,
            "non_zero_frames": 16384,
        }
        valid_conc = {
            "status": "OK",
            "rate_hz": 48000,
            "captured_sample_rate_hz": 48000,
            "channels": 1,
            "captured_channels": 1,
            "play_returncode": 0,
            "clean_sigint_exit": True,
            "non_zero_frames": 16384,
            "metrics": {"snr_db": 24.0, "sample_rate_hz": 48000},
        }
        valid_bin = {
            "status": "OK",
            "rate_hz": 48000,
            "captured_sample_rate_hz": 48000,
            "channels": 1,
            "captured_channels": 1,
            "tone_hz": 19500.0,
            "metrics": {"snr_db": 25.0, "sample_rate_hz": 48000},
        }

        # Non-True passband.usable values (including truthy strings and ints) must FAIL
        for bad_usable in ("false", "true", 1, 0, False, None, [True]):
            gates = hf_sweep.evaluate_stage1_graduation_gates(
                {"usable": bad_usable},
                {"sequential_half_duplex": valid_seq, "concurrent_duplex": valid_conc},
            )
            self.assertEqual(
                gates["stage_1_passband_above_18khz"]["status"],
                "FAIL",
                f"Expected FAIL for passband.usable={bad_usable!r}",
            )
            self.assertFalse(gates["ready_for_production_graduation"])

            assumptions = hf_sweep._evaluate_hardware_assumptions(
                bin_results=[valid_bin],
                duplex_matrix={"sequential_half_duplex": valid_seq, "concurrent_duplex": valid_conc},
                passband={"usable": bad_usable},
            )
            self.assertNotEqual(
                assumptions["microphone_rolloff_above_18khz"],
                "VERIFIED_USABLE_PASSBAND",
                f"Rolloff must not verify for usable={bad_usable!r}",
            )
            self.assertNotEqual(
                assumptions["speaker_rolloff_above_18khz"],
                "VERIFIED_USABLE_PASSBAND",
                f"Rolloff must not verify for usable={bad_usable!r}",
            )

        # Boolean / non-finite concurrent probe fields must fail _is_verified_concurrent_ok,
        # _evaluate_hardware_assumptions, and Stage 1 duplex gate without raising OverflowError
        bad_conc_overrides = (
            {"play_returncode": False},
            {"play_returncode": True},
            {"play_returncode": float("inf")},
            {"captured_channels": True},
            {"channels": True},
            {"captured_sample_rate_hz": float("inf")},
            {"captured_sample_rate_hz": float("-inf")},
            {"captured_sample_rate_hz": float("nan")},
            {"rate_hz": float("inf")},
            {"rate_hz": float("nan")},
            {"metrics": {"snr_db": True, "sample_rate_hz": 48000}},
            {"metrics": {"snr_db": False, "sample_rate_hz": 48000}},
            {"metrics": {"snr_db": 24.0, "sample_rate_hz": float("inf")}},
            {"metrics": {"snr_db": 24.0, "sample_rate_hz": True}},
        )
        for overrides in bad_conc_overrides:
            bad_conc = dict(valid_conc, **overrides)
            self.assertFalse(
                hf_sweep._is_verified_concurrent_ok(bad_conc),
                f"_is_verified_concurrent_ok must reject {overrides!r}",
            )
            gates = hf_sweep.evaluate_stage1_graduation_gates(
                {"usable": True},
                {"sequential_half_duplex": valid_seq, "concurrent_duplex": bad_conc},
            )
            self.assertEqual(
                gates["stage_1_duplex_characterization"]["status"],
                "FAIL",
                f"Stage 1 duplex gate must FAIL for concurrent {overrides!r}",
            )
            assumptions = hf_sweep._evaluate_hardware_assumptions(
                bin_results=[],
                duplex_matrix={"sequential_half_duplex": valid_seq, "concurrent_duplex": bad_conc},
                passband={"usable": False},
            )
            self.assertNotEqual(
                assumptions["concurrent_tinyplay_capture_duplex"],
                "VERIFIED_CONCURRENT_OK",
                f"Duplex assumption must not verify for {overrides!r}",
            )

        # non_zero_frames=True or float("inf") must FAIL for both sequential and concurrent probes
        for bad_frames in (True, False, float("inf"), float("-inf"), float("nan"), 1.5, "100"):
            gates_seq = hf_sweep.evaluate_stage1_graduation_gates(
                {"usable": True},
                {
                    "sequential_half_duplex": dict(valid_seq, non_zero_frames=bad_frames),
                    "concurrent_duplex": valid_conc,
                },
            )
            self.assertEqual(
                gates_seq["stage_1_duplex_characterization"]["status"],
                "FAIL",
                f"Stage 1 duplex gate must FAIL for seq non_zero_frames={bad_frames!r}",
            )
            gates_conc = hf_sweep.evaluate_stage1_graduation_gates(
                {"usable": True},
                {
                    "sequential_half_duplex": valid_seq,
                    "concurrent_duplex": dict(valid_conc, non_zero_frames=bad_frames),
                },
            )
            self.assertEqual(
                gates_conc["stage_1_duplex_characterization"]["status"],
                "FAIL",
                f"Stage 1 duplex gate must FAIL for conc non_zero_frames={bad_frames!r}",
            )

        # _probe_format_matches must return False without raising OverflowError on inf/nan/bool
        for bad_probe in (
            dict(valid_seq, captured_sample_rate_hz=float("inf")),
            dict(valid_seq, captured_sample_rate_hz=float("-inf")),
            dict(valid_seq, captured_sample_rate_hz=float("nan")),
            dict(valid_seq, rate_hz=float("inf")),
            dict(valid_seq, rate_hz=float("nan")),
            dict(valid_seq, captured_channels=True),
            dict(valid_seq, rate_hz=48000.5, captured_sample_rate_hz=48000.5),
        ):
            self.assertFalse(
                hf_sweep._probe_format_matches(bad_probe, require_explicit=True),
                f"_probe_format_matches must return False for {bad_probe!r}",
            )

        # _evaluate_hardware_assumptions must handle non-finite tone_hz / rate_hz safely
        malformed_rate_bins = [
            dict(valid_bin, rate_hz=float("inf"), captured_sample_rate_hz=None),
            dict(valid_bin, rate_hz=float("nan"), captured_sample_rate_hz=None),
            dict(valid_bin, rate_hz=True, captured_sample_rate_hz=None),
            dict(valid_bin, rate_hz=48000, captured_sample_rate_hz=float("inf")),
        ]
        bad_rate_assumptions = hf_sweep._evaluate_hardware_assumptions(
            bin_results=malformed_rate_bins,
            duplex_matrix={},
            passband={"usable": True},
        )
        self.assertEqual(
            bad_rate_assumptions["codec_48khz_96khz_support"],
            "UNVERIFIED_ON_DEVICE",
        )
        self.assertEqual(
            bad_rate_assumptions["microphone_rolloff_above_18khz"],
            "UNVERIFIED_ON_DEVICE",
        )
        self.assertEqual(
            bad_rate_assumptions["speaker_rolloff_above_18khz"],
            "UNVERIFIED_ON_DEVICE",
        )

        malformed_tone_bins = [
            dict(valid_bin, tone_hz=float("inf")),
            dict(valid_bin, tone_hz=float("nan")),
            dict(valid_bin, tone_hz=True),
            dict(valid_bin, tone_hz="20000"),
        ]
        bad_tone_assumptions = hf_sweep._evaluate_hardware_assumptions(
            bin_results=malformed_tone_bins,
            duplex_matrix={},
            passband={"usable": True},
        )
        self.assertEqual(
            bad_tone_assumptions["microphone_rolloff_above_18khz"],
            "UNVERIFIED_ON_DEVICE",
        )
        self.assertEqual(
            bad_tone_assumptions["speaker_rolloff_above_18khz"],
            "UNVERIFIED_ON_DEVICE",
        )

    def test_select_passband_carriers_rejects_nonfinite_snr_rate_and_channel_mismatch(self) -> None:
        bad_bins = [
            {
                "status": "OK",
                "rate_hz": 48000,
                "captured_sample_rate_hz": 48000,
                "channels": 1,
                "captured_channels": 1,
                "tone_hz": 19000.0,
                "metrics": {"snr_db": float("inf"), "sample_rate_hz": 48000},
            },
            {
                "status": "OK",
                "rate_hz": 48000,
                "captured_sample_rate_hz": 48000,
                "channels": 1,
                "captured_channels": 1,
                "tone_hz": 20000.0,
                "metrics": {"snr_db": float("nan"), "sample_rate_hz": 48000},
            },
            {
                "status": "OK",
                "rate_hz": 96000,
                "captured_sample_rate_hz": 48000,
                "channels": 1,
                "captured_channels": 1,
                "tone_hz": 19000.0,
                "metrics": {"snr_db": 28.0, "sample_rate_hz": 48000},
            },
            {
                "status": "OK",
                "rate_hz": 96000,
                "captured_sample_rate_hz": 48000,
                "channels": 1,
                "captured_channels": 1,
                "tone_hz": 20000.0,
                "metrics": {"snr_db": 30.0, "sample_rate_hz": 48000},
            },
            {
                "status": "OK",
                "rate_hz": 48000,
                "captured_sample_rate_hz": 48000,
                "channels": 1,
                "captured_channels": 2,
                "tone_hz": 19500.0,
                "metrics": {"snr_db": 29.0, "sample_rate_hz": 48000},
            },
            {
                "status": "OK",
                "rate_hz": 48000,
                "captured_sample_rate_hz": 48000,
                "channels": 1,
                "captured_channels": 2,
                "tone_hz": 20500.0,
                "metrics": {"snr_db": 29.0, "sample_rate_hz": 48000},
            },
        ]
        pb = hf_sweep.select_passband_carriers(bad_bins)
        self.assertFalse(pb["usable"])
        self.assertEqual(pb["usable_bins"], [])
        self.assertEqual(pb["recommended_bfsk_hz"], [])
        self.assertIsNone(pb["recommended_sample_rate_hz"])

    def test_stereo_wav_for_mono_request_rejected_across_hf_sweep_and_modem_rx(self) -> None:
        import struct
        import wave
        from unittest import mock

        stub_play = _write_executable(
            os.path.join(self.tmpdir, "stereo_test_play.py"),
            "#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n",
        )
        # Stub tinycap that writes a 2-channel stereo WAV even when -c 1 is requested
        stub_cap_stereo = _write_executable(
            os.path.join(self.tmpdir, "stub_cap_stereo.py"),
            "#!/usr/bin/env python3\n"
            "import math, signal, struct, sys, time, wave\n"
            "out = sys.argv[1]\n"
            "rate = int(sys.argv[sys.argv.index('-r') + 1])\n"
            "running = True\n"
            "def _stop(s, f):\n"
            "    global running\n"
            "    running = False\n"
            "signal.signal(signal.SIGINT, _stop)\n"
            "with open(out + '.ready', 'w') as rf:\n"
            "    rf.write('ready')\n"
            "while running:\n"
            "    time.sleep(0.01)\n"
            "n = 8192\n"
            "buf = []\n"
            "for i in range(n):\n"
            "    s = int(round(0.4 * 32767 * math.sin(2*math.pi*19000*i/rate)))\n"
            "    buf.extend((s, s))\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(2); wf.setsampwidth(2); wf.setframerate(rate)\n"
            "    wf.writeframes(struct.pack('<%dh' % len(buf), *buf))\n"
            "sys.exit(0)\n",
        )

        # 1. Sequential half-duplex probe rejects stereo WAV under -c 1
        seq_res = hf_sweep.run_sequential_half_duplex_probe(
            rate=48000,
            tone_hz=19000.0,
            window_s=1.0,
            tinycap_bin=stub_cap_stereo,
            tinyplay_bin=stub_play,
            alsa_lock=self.alsa_lock,
        )
        self.assertEqual(seq_res["status"], STANDBY_UNSUPPORTED_RATE)
        self.assertEqual(seq_res["captured_channels"], 2)
        self.assertIn("channel mismatch", seq_res.get("detail", ""))

        # 2. Concurrent duplex probe rejects stereo WAV under -c 1
        conc_res = hf_sweep.run_concurrent_duplex_probe(
            rate=48000,
            tone_hz=19000.0,
            window_s=1.0,
            tinycap_bin=stub_cap_stereo,
            tinyplay_bin=stub_play,
            alsa_lock=self.alsa_lock,
        )
        self.assertEqual(conc_res["status"], STANDBY_UNSUPPORTED_RATE)
        self.assertEqual(conc_res["captured_channels"], 2)
        self.assertIsNone(conc_res["metrics"])
        self.assertIn("channel mismatch", conc_res.get("detail", ""))

        # 3. demodulate_wav exposes captured_channels for both stereo and mono WAVs
        payload = b"STEREO-CHECK-0001"
        mod = modem.modulate_packet(
            payload,
            modulation=modem.MOD_BFSK,
            fec=modem.FEC_HAMMING74,
            carriers_hz=(19000.0, 20000.0),
            sample_rate=48000,
        )
        mono_wav = os.path.join(self.tmpdir, "pkt_mono.wav")
        modem.write_pcm16_wav(mono_wav, mod["samples"], 48000)
        mono_demod = modem.demodulate_wav(
            mono_wav,
            modulation=modem.MOD_BFSK,
            fec=modem.FEC_HAMMING74,
            carriers_hz=(19000.0, 20000.0),
        )
        self.assertTrue(mono_demod["decoded"])
        self.assertEqual(mono_demod["captured_channels"], 1)

        stereo_wav = os.path.join(self.tmpdir, "pkt_stereo.wav")
        stereo_ints = []
        for s in mod["samples"]:
            iv = int(max(-32767, min(32767, round(s * 32767.0))))
            stereo_ints.extend((iv, iv))
        with wave.open(stereo_wav, "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(48000)
            wf.writeframes(struct.pack("<%dh" % len(stereo_ints), *stereo_ints))

        stereo_demod = modem.demodulate_wav(
            stereo_wav,
            modulation=modem.MOD_BFSK,
            fec=modem.FEC_HAMMING74,
            carriers_hz=(19000.0, 20000.0),
        )
        self.assertEqual(stereo_demod["captured_channels"], 2)

        # 4. modem.receive_packet rejects stereo WAV under -c 1 WITHOUT running demodulation
        stub_cap_pkt_stereo = _write_executable(
            os.path.join(self.tmpdir, "stub_cap_pkt_stereo.py"),
            "#!/usr/bin/env python3\n"
            "import shutil, sys\n"
            f"shutil.copyfile({stereo_wav!r}, sys.argv[1])\n"
            "sys.exit(0)\n",
        )
        rx_jsonl = os.path.join(self.tmpdir, "rx_stereo.jsonl")
        with mock.patch.object(modem, "demodulate_wav") as mock_demod:
            rx_res = modem.receive_packet(
                modulation=modem.MOD_BFSK,
                fec=modem.FEC_HAMMING74,
                carriers_hz=(19000.0, 20000.0),
                sample_rate=48000,
                window_s=1.0,
                tinycap_bin=stub_cap_pkt_stereo,
                alsa_lock=self.alsa_lock,
                lock_file=self.inst_lock,
                jsonl_path=rx_jsonl,
                env={ENV_OPT_IN: "1"},
            )
        mock_demod.assert_not_called()
        self.assertEqual(rx_res["status"], STANDBY_UNSUPPORTED_RATE)
        self.assertTrue(rx_res["standby"])
        self.assertEqual(rx_res["captured_channels"], 2)
        self.assertIn("channel mismatch", rx_res.get("detail", ""))
        self.assertFalse(os.path.exists(rx_jsonl))


class TestFailClosedSweepReportLoader(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="test_ultrasonic_fail_closed_")
        self.alsa_lock = os.path.join(self.tmpdir, "alsa.lock")
        self.inst_lock = os.path.join(self.tmpdir, "inst.lock")
        self.jsonl_path = os.path.join(self.tmpdir, "events.jsonl")
        self.sentinel = os.path.join(self.tmpdir, "spawned.flag")
        self.sentinel_bin = _write_executable(
            os.path.join(self.tmpdir, "sentinel_audio.py"),
            "#!/usr/bin/env python3\n"
            "import sys\n"
            f"open({self.sentinel!r}, 'w').write('SPAWNED')\n"
            "sys.exit(0)\n",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_text(self, name: str, content: str) -> str:
        path = os.path.join(self.tmpdir, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
        return path

    def _write_json(self, name: str, obj: object) -> str:
        return self._write_text(name, json.dumps(obj))

    def test_corrupt_unreadable_non_object_and_non_regular_reports_fail_closed(self) -> None:
        invalid_utf8 = os.path.join(self.tmpdir, "invalid_utf8.json")
        with open(invalid_utf8, "wb") as fh:
            fh.write(b"\xff\xfe\xfd")

        dir_path = os.path.join(self.tmpdir, "report_dir")
        os.mkdir(dir_path)

        broken_link = os.path.join(self.tmpdir, "broken_link.json")
        os.symlink(os.path.join(self.tmpdir, "does_not_exist.json"), broken_link)

        cases = [
            ("truncated", self._write_text("truncated.json", '{"status": "OK", "passband": {')),
            ("empty", self._write_text("empty.json", "")),
            ("list_root", self._write_text("list_root.json", "[]")),
            ("null_root", self._write_text("null_root.json", "null")),
            ("string_root", self._write_text("string_root.json", '"not-an-object"')),
            ("int_root", self._write_text("int_root.json", "48000")),
            ("invalid_utf8", invalid_utf8),
            ("directory", dir_path),
            ("broken_symlink", broken_link),
            ("passband_null", self._write_json("pb_null.json", {"passband": None})),
            ("passband_list", self._write_json("pb_list.json", {"passband": [19000, 20000]})),
            ("passband_str", self._write_json("pb_str.json", {"passband": "bad"})),
            (
                "per_rate_list",
                self._write_json(
                    "pr_list.json",
                    {
                        "passband": {
                            "usable": True,
                            "recommended_bfsk_hz": [19000.0, 20000.0],
                            "per_rate": [],
                        }
                    },
                ),
            ),
            (
                "per_rate_null",
                self._write_json(
                    "pr_null.json",
                    {
                        "passband": {
                            "usable": True,
                            "recommended_bfsk_hz": [19000.0, 20000.0],
                            "per_rate": None,
                        }
                    },
                ),
            ),
        ]

        for label, path in cases:
            with self.subTest(case=label):
                prof_auto = modem.load_profile_from_sweep_report(
                    path, modulation=modem.MOD_BFSK, sample_rate=None
                )
                self.assertFalse(prof_auto["usable"])
                self.assertEqual(prof_auto["carriers_hz"], ())
                self.assertEqual(prof_auto["report_path"], path)
                self.assertTrue(prof_auto["detail"])

                prof_48k = modem.load_profile_from_sweep_report(
                    path, modulation=modem.MOD_BFSK, sample_rate=48000
                )
                self.assertFalse(prof_48k["usable"])
                self.assertEqual(prof_48k["carriers_hz"], ())
                self.assertTrue(prof_48k["detail"])

                # Backward-compatible carrier helper continues returning defaults
                self.assertEqual(
                    modem.load_carriers_from_sweep_report(path, modulation=modem.MOD_BFSK),
                    modem.DEFAULT_BFSK_CARRIERS,
                )

        # Non-mapping per_rate entry for an explicit rate also fails closed
        bad_entry = self._write_json(
            "bad_per_rate_entry.json",
            {
                "passband": {
                    "usable": True,
                    "recommended_sample_rate_hz": 48000,
                    "recommended_bfsk_hz": [19000.0, 20000.0],
                    "per_rate": {"48000": "corrupt"},
                }
            },
        )
        prof_bad_entry = modem.load_profile_from_sweep_report(
            bad_entry, modulation=modem.MOD_BFSK, sample_rate=48000
        )
        self.assertFalse(prof_bad_entry["usable"])
        self.assertTrue(prof_bad_entry["detail"])

        # Unreadable file (skip permission check only if running as root)
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            unreadable = self._write_json(
                "unreadable.json",
                {"passband": {"usable": True, "recommended_bfsk_hz": [19000.0, 20000.0]}},
            )
            os.chmod(unreadable, 0o000)
            try:
                prof_unreadable = modem.load_profile_from_sweep_report(
                    unreadable, modulation=modem.MOD_BFSK, sample_rate=None
                )
                self.assertFalse(prof_unreadable["usable"])
                self.assertTrue(prof_unreadable["detail"])
                self.assertEqual(
                    modem.load_carriers_from_sweep_report(unreadable, modulation=modem.MOD_BFSK),
                    modem.DEFAULT_BFSK_CARRIERS,
                )
            finally:
                os.chmod(unreadable, 0o600)

    def test_malformed_recommended_sample_rate_fails_closed_without_legacy_fallthrough(self) -> None:
        bad_rates = ["96000Hz", "48000", True, False, 48000.0, 0, -48000]
        for idx, bad_rate in enumerate(bad_rates):
            with self.subTest(bad_rate=bad_rate):
                # With per_rate marking 48000 unusable and 96000 usable
                with_per_rate = self._write_json(
                    f"malformed_rec_pr_{idx}.json",
                    {
                        "status": "OK",
                        "passband": {
                            "usable": True,
                            "recommended_sample_rate_hz": bad_rate,
                            "recommended_bfsk_hz": [19500.0, 20500.0],
                            "per_rate": {
                                "48000": {"rate_hz": 48000, "usable": False, "recommended_bfsk_hz": []},
                                "96000": {
                                    "rate_hz": 96000,
                                    "usable": True,
                                    "recommended_bfsk_hz": [19500.0, 20500.0],
                                },
                            },
                        },
                    },
                )
                for req in (None, 48000):
                    prof = modem.load_profile_from_sweep_report(
                        with_per_rate, modulation=modem.MOD_BFSK, sample_rate=req
                    )
                    self.assertFalse(prof["usable"])
                    self.assertEqual(prof["usable_rates_hz"], [96000])
                    self.assertIn("recommended_sample_rate_hz", prof["detail"])

                # Without per_rate: must NOT fall through to legacy unlabeled branch
                without_per_rate = self._write_json(
                    f"malformed_rec_nopr_{idx}.json",
                    {
                        "status": "OK",
                        "passband": {
                            "usable": True,
                            "recommended_sample_rate_hz": bad_rate,
                            "recommended_bfsk_hz": [19000.0, 20000.0],
                        },
                    },
                )
                for req in (None, 48000):
                    prof = modem.load_profile_from_sweep_report(
                        without_per_rate, modulation=modem.MOD_BFSK, sample_rate=req
                    )
                    self.assertFalse(prof["usable"])
                    self.assertEqual(prof["usable_rates_hz"], [])
                    self.assertIn("recommended_sample_rate_hz", prof["detail"])

    def test_absent_recommended_rate_checks_per_rate_and_preserves_legacy_and_missing(self) -> None:
        # 1. Absent recommended_sample_rate_hz + per_rate marks 48000 unusable -> fail closed
        no_rec_48k_unusable = self._write_json(
            "no_rec_48k_unusable.json",
            {
                "status": "OK",
                "passband": {
                    "usable": True,
                    "recommended_bfsk_hz": [19500.0, 20500.0],
                    "per_rate": {
                        "48000": {"rate_hz": 48000, "usable": False, "recommended_bfsk_hz": []},
                        "96000": {
                            "rate_hz": 96000,
                            "usable": True,
                            "recommended_bfsk_hz": [19500.0, 20500.0],
                        },
                    },
                },
            },
        )
        prof_unusable = modem.load_profile_from_sweep_report(
            no_rec_48k_unusable, modulation=modem.MOD_BFSK, sample_rate=None
        )
        self.assertFalse(prof_unusable["usable"])
        self.assertEqual(prof_unusable["usable_rates_hz"], [96000])
        self.assertTrue(prof_unusable["detail"])

        # 2. Absent recommended_sample_rate_hz + per_rate omits 48000 -> fail closed
        no_rec_48k_missing = self._write_json(
            "no_rec_48k_missing.json",
            {
                "status": "OK",
                "passband": {
                    "usable": True,
                    "recommended_bfsk_hz": [19500.0, 20500.0],
                    "per_rate": {
                        "96000": {
                            "rate_hz": 96000,
                            "usable": True,
                            "recommended_bfsk_hz": [19500.0, 20500.0],
                        },
                    },
                },
            },
        )
        prof_missing_48k = modem.load_profile_from_sweep_report(
            no_rec_48k_missing, modulation=modem.MOD_BFSK, sample_rate=None
        )
        self.assertFalse(prof_missing_48k["usable"])
        self.assertEqual(prof_missing_48k["usable_rates_hz"], [96000])

        # 3. Absent recommended_sample_rate_hz + per_rate marks 48000 usable -> resolves 48000
        no_rec_48k_ok = self._write_json(
            "no_rec_48k_ok.json",
            {
                "status": "OK",
                "passband": {
                    "usable": True,
                    "recommended_bfsk_hz": [19000.0, 20000.0],
                    "per_rate": {
                        "48000": {
                            "rate_hz": 48000,
                            "usable": True,
                            "recommended_bfsk_hz": [19000.0, 20000.0],
                        },
                    },
                },
            },
        )
        prof_48k_ok = modem.load_profile_from_sweep_report(
            no_rec_48k_ok, modulation=modem.MOD_BFSK, sample_rate=None
        )
        self.assertTrue(prof_48k_ok["usable"])
        self.assertEqual(prof_48k_ok["sample_rate_hz"], 48000)
        self.assertEqual(prof_48k_ok["carriers_hz"], (19000.0, 20000.0))

        # 4. Valid legacy unlabeled report (no per_rate, no recommended_sample_rate_hz)
        legacy_path = self._write_json(
            "legacy_ok.json",
            {
                "status": "OK",
                "passband": {
                    "usable": True,
                    "recommended_bfsk_hz": [19000.0, 20000.0],
                },
            },
        )
        for req in (None, 48000):
            prof_legacy = modem.load_profile_from_sweep_report(
                legacy_path, modulation=modem.MOD_BFSK, sample_rate=req
            )
            self.assertTrue(prof_legacy["usable"])
            self.assertEqual(prof_legacy["sample_rate_hz"], 48000)
            self.assertEqual(prof_legacy["carriers_hz"], (19000.0, 20000.0))

        # 5. Absent report path still returns default fallback
        absent_path = os.path.join(self.tmpdir, "absent_sweep_report.json")
        prof_default = modem.load_profile_from_sweep_report(
            absent_path, modulation=modem.MOD_BFSK, sample_rate=None
        )
        self.assertTrue(prof_default["usable"])
        self.assertEqual(prof_default["source"], "default")
        self.assertEqual(prof_default["sample_rate_hz"], modem.DEFAULT_SAMPLE_RATE)
        self.assertEqual(prof_default["carriers_hz"], modem.DEFAULT_BFSK_CARRIERS)

    def test_tx_and_rx_standby_hf_unusable_zero_spawns_and_zero_alsa_lock_on_corrupt_reports(self) -> None:
        from unittest import mock

        dir_path = os.path.join(self.tmpdir, "dir_report")
        os.mkdir(dir_path)

        malformed_rate_path = self._write_json(
            "tx_rx_malformed_rate.json",
            {
                "status": "OK",
                "passband": {
                    "usable": True,
                    "recommended_sample_rate_hz": "96000Hz",
                    "recommended_bfsk_hz": [19500.0, 20500.0],
                    "per_rate": {
                        "48000": {"rate_hz": 48000, "usable": False, "recommended_bfsk_hz": []},
                        "96000": {
                            "rate_hz": 96000,
                            "usable": True,
                            "recommended_bfsk_hz": [19500.0, 20500.0],
                        },
                    },
                },
            },
        )

        fixtures = [
            ("truncated", self._write_text("tx_rx_trunc.json", '{"passband": {'), []),
            ("empty", self._write_text("tx_rx_empty.json", ""), []),
            ("list_root", self._write_text("tx_rx_list.json", "[]"), []),
            ("null_root", self._write_text("tx_rx_null.json", "null"), []),
            ("directory", dir_path, []),
            ("non_mapping_passband", self._write_json("tx_rx_pb_list.json", {"passband": []}), []),
            ("malformed_rate", malformed_rate_path, [96000]),
        ]

        for label, fixture_path, expected_rates in fixtures:
            with self.subTest(fixture=label):
                with mock.patch.object(
                    modem.acoustic_probe,
                    "acquire_alsa_lock_nb",
                    side_effect=AssertionError("ALSA_LOCK must not be acquired on unusable report"),
                ) as mock_alsa:
                    tx_res = modem.transmit_packet(
                        b"FAIL-CLOSED-TX",
                        modulation=modem.MOD_BFSK,
                        fec=modem.FEC_HAMMING74,
                        sweep_report_path=fixture_path,
                        sample_rate=None,
                        window_s=2.0,
                        tinyplay_bin=self.sentinel_bin,
                        alsa_lock=self.alsa_lock,
                        lock_file=self.inst_lock,
                        jsonl_path=self.jsonl_path,
                        env={ENV_OPT_IN: "1"},
                    )
                    self.assertEqual(tx_res["status"], STANDBY_HF_UNUSABLE)
                    self.assertTrue(tx_res["standby"])
                    self.assertEqual(tx_res["reason"], STANDBY_HF_UNUSABLE)
                    self.assertEqual(tx_res["sweep_report_path"], fixture_path)
                    self.assertEqual(tx_res["usable_sample_rates_hz"], expected_rates)
                    self.assertTrue(tx_res["detail"])

                    rx_res = modem.receive_packet(
                        modulation=modem.MOD_BFSK,
                        fec=modem.FEC_HAMMING74,
                        sweep_report_path=fixture_path,
                        sample_rate=None,
                        window_s=1.0,
                        tinycap_bin=self.sentinel_bin,
                        alsa_lock=self.alsa_lock,
                        lock_file=self.inst_lock,
                        jsonl_path=self.jsonl_path,
                        env={ENV_OPT_IN: "1"},
                    )
                    self.assertEqual(rx_res["status"], STANDBY_HF_UNUSABLE)
                    self.assertTrue(rx_res["standby"])
                    self.assertEqual(rx_res["reason"], STANDBY_HF_UNUSABLE)
                    self.assertEqual(rx_res["sweep_report_path"], fixture_path)
                    self.assertEqual(rx_res["usable_sample_rates_hz"], expected_rates)
                    self.assertTrue(rx_res["detail"])

                    mock_alsa.assert_not_called()
                    self.assertFalse(os.path.exists(self.sentinel))

    def test_validate_carriers_rejects_non_finite_and_boolean_values(self) -> None:
        bfsk_bad = [
            ("nan_first", (float("nan"), 20000.0)),
            ("nan_second", (19000.0, float("nan"))),
            ("both_nan", (float("nan"), float("nan"))),
            ("pos_inf", (19000.0, float("inf"))),
            ("neg_inf", (float("-inf"), 20000.0)),
            ("str_nan", ("nan", 20000.0)),
            ("str_inf", ("inf", 20000.0)),
            ("bool_true", (True, 20000.0)),
            ("bool_false", (19000.0, False)),
        ]
        for label, carriers in bfsk_bad:
            with self.subTest(modulation=modem.MOD_BFSK, case=label):
                with self.assertRaises(ValueError):
                    modem.validate_carriers(carriers, modulation=modem.MOD_BFSK, sample_rate=48000)

        fsk4_bad = [
            ("nan_in_4fsk", (18500.0, float("nan"), 19500.0, 20500.0)),
            ("inf_in_4fsk", (18500.0, 19500.0, float("inf"), 20500.0)),
            ("neg_inf_in_4fsk", (float("-inf"), 18500.0, 19500.0, 20500.0)),
            ("bool_in_4fsk", (18500.0, True, 19500.0, 20500.0)),
        ]
        for label, carriers in fsk4_bad:
            with self.subTest(modulation=modem.MOD_4FSK, case=label):
                with self.assertRaises(ValueError):
                    modem.validate_carriers(carriers, modulation=modem.MOD_4FSK, sample_rate=48000)

        # Valid finite ints and floats continue to pass and sort cleanly
        self.assertEqual(
            modem.validate_carriers((20000, 19000.5), modulation=modem.MOD_BFSK, sample_rate=48000),
            (19000.5, 20000.0),
        )

    def test_sweep_report_with_non_standard_json_constants_and_bool_carriers_fails_closed(
        self,
    ) -> None:
        from unittest import mock

        fixtures = [
            (
                "json_nan_carrier",
                self._write_text(
                    "nan_carrier.json",
                    '{"status": "OK", "passband": {"usable": true, '
                    '"recommended_sample_rate_hz": 48000, '
                    '"recommended_bfsk_hz": [NaN, 20000.0]}}',
                ),
            ),
            (
                "json_pos_inf_carrier",
                self._write_text(
                    "pos_inf_carrier.json",
                    '{"status": "OK", "passband": {"usable": true, '
                    '"recommended_sample_rate_hz": 48000, '
                    '"recommended_bfsk_hz": [19000.0, Infinity]}}',
                ),
            ),
            (
                "json_neg_inf_carrier",
                self._write_text(
                    "neg_inf_carrier.json",
                    '{"status": "OK", "passband": {"usable": true, '
                    '"recommended_sample_rate_hz": 48000, '
                    '"recommended_bfsk_hz": [-Infinity, 20000.0]}}',
                ),
            ),
            (
                "json_nan_metadata",
                self._write_text(
                    "nan_metadata.json",
                    '{"status": "OK", "passband": {"usable": true, '
                    '"recommended_sample_rate_hz": 48000, '
                    '"recommended_bfsk_hz": [19000.0, 20000.0], '
                    '"peak_snr_db": NaN}}',
                ),
            ),
            (
                "json_bool_carrier",
                self._write_json(
                    "bool_carrier.json",
                    {
                        "status": "OK",
                        "passband": {
                            "usable": True,
                            "recommended_sample_rate_hz": 48000,
                            "recommended_bfsk_hz": [True, 20000.0],
                        },
                    },
                ),
            ),
        ]

        for label, fixture_path in fixtures:
            with self.subTest(fixture=label):
                for req in (None, 48000):
                    prof = modem.load_profile_from_sweep_report(
                        fixture_path, modulation=modem.MOD_BFSK, sample_rate=req
                    )
                    self.assertFalse(prof["usable"])
                    self.assertEqual(prof["carriers_hz"], ())
                    self.assertEqual(prof["report_path"], fixture_path)
                    self.assertTrue(prof["detail"])

                # Backward-compatible helper falls back to default carriers
                self.assertEqual(
                    modem.load_carriers_from_sweep_report(
                        fixture_path, modulation=modem.MOD_BFSK
                    ),
                    modem.DEFAULT_BFSK_CARRIERS,
                )

                with mock.patch.object(
                    modem.acoustic_probe,
                    "acquire_alsa_lock_nb",
                    side_effect=AssertionError("ALSA_LOCK must not be acquired on unusable report"),
                ) as mock_alsa:
                    tx_res = modem.transmit_packet(
                        b"NON-FINITE-TX",
                        modulation=modem.MOD_BFSK,
                        fec=modem.FEC_HAMMING74,
                        sweep_report_path=fixture_path,
                        sample_rate=None,
                        window_s=2.0,
                        tinyplay_bin=self.sentinel_bin,
                        alsa_lock=self.alsa_lock,
                        lock_file=self.inst_lock,
                        jsonl_path=self.jsonl_path,
                        env={ENV_OPT_IN: "1"},
                    )
                    self.assertEqual(tx_res["status"], STANDBY_HF_UNUSABLE)
                    self.assertTrue(tx_res["standby"])
                    self.assertEqual(tx_res["reason"], STANDBY_HF_UNUSABLE)
                    self.assertEqual(tx_res["sweep_report_path"], fixture_path)
                    self.assertTrue(tx_res["detail"])

                    rx_res = modem.receive_packet(
                        modulation=modem.MOD_BFSK,
                        fec=modem.FEC_HAMMING74,
                        sweep_report_path=fixture_path,
                        sample_rate=None,
                        window_s=1.0,
                        tinycap_bin=self.sentinel_bin,
                        alsa_lock=self.alsa_lock,
                        lock_file=self.inst_lock,
                        jsonl_path=self.jsonl_path,
                        env={ENV_OPT_IN: "1"},
                    )
                    self.assertEqual(rx_res["status"], STANDBY_HF_UNUSABLE)
                    self.assertTrue(rx_res["standby"])
                    self.assertEqual(rx_res["reason"], STANDBY_HF_UNUSABLE)
                    self.assertEqual(rx_res["sweep_report_path"], fixture_path)
                    self.assertTrue(rx_res["detail"])

                    mock_alsa.assert_not_called()
                    self.assertFalse(os.path.exists(self.sentinel))

    def test_write_pcm16_wav_rejects_non_finite_and_boolean_samples_without_creating_file(
        self,
    ) -> None:
        bad_batches = [
            ("nan", [0.0, float("nan"), 0.5]),
            ("pos_inf", [0.0, float("inf")]),
            ("neg_inf", [float("-inf"), 0.0]),
            ("bool_true", [0.0, True, -0.5]),
            ("bool_false", [False, 0.25]),
        ]
        for label, samples in bad_batches:
            with self.subTest(case=label):
                wav_path = os.path.join(self.tmpdir, f"bad_{label}.wav")
                with self.assertRaises(ValueError):
                    modem.write_pcm16_wav(wav_path, samples, 48000)
                self.assertFalse(
                    os.path.exists(wav_path),
                    f"write_pcm16_wav must not create {wav_path} on invalid samples",
                )

        # Valid finite float and int samples still write cleanly
        import struct
        import wave

        good_wav = os.path.join(self.tmpdir, "good.wav")
        modem.write_pcm16_wav(good_wav, [-1.5, -1.0, 0, 0.5, 1.0, 2.0], 48000)
        self.assertTrue(os.path.isfile(good_wav))
        with wave.open(good_wav, "rb") as wf:
            self.assertEqual(wf.getnchannels(), 1)
            self.assertEqual(wf.getsampwidth(), 2)
            self.assertEqual(wf.getframerate(), 48000)
            raw = wf.readframes(wf.getnframes())
        decoded = struct.unpack("<%dh" % (len(raw) // 2), raw)
        self.assertEqual(decoded, (-32767, -32767, 0, 16384, 32767, 32767))

    def test_valid_symlink_oversized_fifo_and_toctou_sweep_reports_fail_closed(self) -> None:
        from unittest import mock

        valid_payload = {
            "status": "OK",
            "passband": {
                "usable": True,
                "recommended_sample_rate_hz": 48000,
                "recommended_bfsk_hz": [19000.0, 20000.0],
            },
        }
        valid_report = self._write_json("valid_report.json", valid_payload)

        # Sanity: valid regular report loads cleanly
        ok_prof = modem.load_profile_from_sweep_report(
            valid_report, modulation=modem.MOD_BFSK, sample_rate=None
        )
        self.assertTrue(ok_prof["usable"])
        self.assertEqual(ok_prof["source"], "sweep_report")
        self.assertEqual(ok_prof["carriers_hz"], (19000.0, 20000.0))

        # Missing report path still returns default profile
        missing_path = os.path.join(self.tmpdir, "does_not_exist.json")
        missing_prof = modem.load_profile_from_sweep_report(
            missing_path, modulation=modem.MOD_BFSK, sample_rate=None
        )
        self.assertTrue(missing_prof["usable"])
        self.assertEqual(missing_prof["source"], "default")

        # Valid symlink pointing to valid JSON report must fail closed via O_NOFOLLOW/ELOOP
        valid_symlink = os.path.join(self.tmpdir, "valid_symlink.json")
        os.symlink(valid_report, valid_symlink)

        # Symlinked parent directory containing a valid regular file must fail closed via lstat
        real_subdir = os.path.join(self.tmpdir, "real_subdir")
        os.mkdir(real_subdir)
        nested_valid = os.path.join(real_subdir, "report.json")
        with open(nested_valid, "w", encoding="utf-8") as fh:
            json.dump(valid_payload, fh)
        symlink_dir = os.path.join(self.tmpdir, "symlink_dir")
        os.symlink(real_subdir, symlink_dir)
        via_symlink_dir = os.path.join(symlink_dir, "report.json")

        # Oversized regular JSON report (> MAX_SWEEP_REPORT_BYTES) must fail closed
        oversized_path = os.path.join(self.tmpdir, "oversized_report.json")
        pad = "A" * (modem.MAX_SWEEP_REPORT_BYTES + 1024)
        with open(oversized_path, "w", encoding="utf-8") as fh:
            json.dump({**valid_payload, "padding": pad}, fh)
        self.assertGreater(os.path.getsize(oversized_path), modem.MAX_SWEEP_REPORT_BYTES)

        # FIFO (non-regular file) must fail closed without blocking
        fifo_path = os.path.join(self.tmpdir, "report.fifo")
        os.mkfifo(fifo_path)

        fixtures = [
            ("valid_symlink", valid_symlink),
            ("symlink_parent_dir", via_symlink_dir),
            ("oversized_report", oversized_path),
            ("fifo_non_regular", fifo_path),
        ]

        for label, fixture_path in fixtures:
            with self.subTest(fixture=label):
                for req in (None, 48000):
                    prof = modem.load_profile_from_sweep_report(
                        fixture_path, modulation=modem.MOD_BFSK, sample_rate=req
                    )
                    self.assertFalse(prof["usable"])
                    self.assertEqual(prof["carriers_hz"], ())
                    self.assertEqual(prof["report_path"], fixture_path)
                    self.assertTrue(prof["detail"])

                with mock.patch.object(
                    modem.acoustic_probe,
                    "acquire_alsa_lock_nb",
                    side_effect=AssertionError("ALSA_LOCK must not be acquired on unusable report"),
                ) as mock_alsa:
                    tx_res = modem.transmit_packet(
                        b"HARDENED-TX",
                        modulation=modem.MOD_BFSK,
                        fec=modem.FEC_HAMMING74,
                        sweep_report_path=fixture_path,
                        sample_rate=None,
                        window_s=2.0,
                        tinyplay_bin=self.sentinel_bin,
                        alsa_lock=self.alsa_lock,
                        lock_file=self.inst_lock,
                        jsonl_path=self.jsonl_path,
                        env={ENV_OPT_IN: "1"},
                    )
                    self.assertEqual(tx_res["status"], STANDBY_HF_UNUSABLE)
                    self.assertTrue(tx_res["standby"])
                    self.assertEqual(tx_res["reason"], STANDBY_HF_UNUSABLE)
                    self.assertEqual(tx_res["sweep_report_path"], fixture_path)

                    rx_res = modem.receive_packet(
                        modulation=modem.MOD_BFSK,
                        fec=modem.FEC_HAMMING74,
                        sweep_report_path=fixture_path,
                        sample_rate=None,
                        window_s=1.0,
                        tinycap_bin=self.sentinel_bin,
                        alsa_lock=self.alsa_lock,
                        lock_file=self.inst_lock,
                        jsonl_path=self.jsonl_path,
                        env={ENV_OPT_IN: "1"},
                    )
                    self.assertEqual(rx_res["status"], STANDBY_HF_UNUSABLE)
                    self.assertTrue(rx_res["standby"])
                    self.assertEqual(rx_res["reason"], STANDBY_HF_UNUSABLE)
                    self.assertEqual(rx_res["sweep_report_path"], fixture_path)

                    mock_alsa.assert_not_called()
                    self.assertFalse(os.path.exists(self.sentinel))

        # TOCTOU growth: file reports small size via fstat but streams > MAX_SWEEP_REPORT_BYTES
        real_fstat = os.fstat

        def _fake_small_fstat(fd: int) -> object:
            st = real_fstat(fd)
            return os.stat_result(
                (st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid, 64, st.st_atime, st.st_mtime, st.st_ctime)
            )

        with mock.patch("deck.lab.ultrasonic_modem.modem.os.fstat", side_effect=_fake_small_fstat):
            toctou_prof = modem.load_profile_from_sweep_report(
                oversized_path, modulation=modem.MOD_BFSK, sample_rate=None
            )
            self.assertFalse(toctou_prof["usable"])
            self.assertEqual(toctou_prof["carriers_hz"], ())
            self.assertIn("exceeds maximum size", toctou_prof["detail"])


class TestDspParameterValidation(unittest.TestCase):
    def test_samples_per_symbol_rejects_invalid_values(self) -> None:
        bad_values = [0, 1, -4, True, False, 2.5, "96"]
        mod_ok = modem.modulate_packet(b"OK")
        valid_samples = mod_ok["samples"]

        for bad in bad_values:
            with self.subTest(samples_per_symbol=bad):
                with self.assertRaises(ValueError):
                    modem.estimate_packet_duration_s(4, samples_per_symbol=bad)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    modem.max_payload_bytes_for_window(samples_per_symbol=bad)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    modem.modulate_packet(b"TEST", samples_per_symbol=bad)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    modem.demodulate_samples(valid_samples, samples_per_symbol=bad)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    modem._estimate_cfo_hz(
                        valid_samples, 0, bad, 19000.0, 20000.0, 48000.0, [1.0, 1.0]  # type: ignore[arg-type]
                    )

        # Boundary: samples_per_symbol=2 succeeds without IndexError
        dur = modem.estimate_packet_duration_s(4, samples_per_symbol=2)
        self.assertGreater(dur, 0.0)
        mod_min = modem.modulate_packet(b"AB", samples_per_symbol=2)
        self.assertEqual(mod_min["samples_per_symbol"], 2)
        self.assertGreater(len(mod_min["samples"]), 0)

    def test_silence_durations_reject_non_finite_negative_and_boolean(self) -> None:
        bad_values = [-0.01, -1.0, float("nan"), float("inf"), float("-inf"), True, False, 1e308]
        for bad in bad_values:
            with self.subTest(lead_silence_s=bad):
                with self.assertRaises(ValueError):
                    modem.estimate_packet_duration_s(4, lead_silence_s=bad)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    modem.max_payload_bytes_for_window(lead_silence_s=bad)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    modem.modulate_packet(b"TEST", lead_silence_s=bad)  # type: ignore[arg-type]

            with self.subTest(tail_silence_s=bad):
                with self.assertRaises(ValueError):
                    modem.estimate_packet_duration_s(4, tail_silence_s=bad)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    modem.max_payload_bytes_for_window(tail_silence_s=bad)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    modem.modulate_packet(b"TEST", tail_silence_s=bad)  # type: ignore[arg-type]

        # Boundary: zero silence succeeds
        mod_zero = modem.modulate_packet(b"OK", lead_silence_s=0.0, tail_silence_s=0.0)
        self.assertGreater(len(mod_zero["samples"]), 0)

    def test_max_cfo_hz_rejects_non_finite_negative_boolean_and_excessive(self) -> None:
        mod_ok = modem.modulate_packet(b"CFO-TEST")
        samples = mod_ok["samples"]
        n_sym = mod_ok["samples_per_symbol"]
        window = modem._hann_window(n_sym)

        bad_values = [
            -1.0,
            -0.001,
            float("nan"),
            float("inf"),
            float("-inf"),
            True,
            False,
            modem.MAX_CFO_HZ_LIMIT + 1.0,
            1e9,
        ]
        for bad in bad_values:
            with self.subTest(max_cfo_hz=bad):
                with self.assertRaises(ValueError):
                    modem.demodulate_samples(samples, max_cfo_hz=bad)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    modem.demodulate_samples([], max_cfo_hz=bad)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    modem._estimate_cfo_hz(
                        samples, 0, n_sym, 19000.0, 20000.0, 48000.0, window, max_cfo_hz=bad  # type: ignore[arg-type]
                    )

        # Boundary: 0.0 Hz and default 120.0 Hz succeed
        res_zero = modem.demodulate_samples(samples, max_cfo_hz=0.0)
        self.assertTrue(res_zero["decoded"])
        self.assertEqual(res_zero["payload"], b"CFO-TEST")

    def test_window_s_and_amplitude_reject_non_finite_and_boolean(self) -> None:
        bad_values = [float("nan"), float("inf"), float("-inf"), True, False]
        for bad in bad_values:
            with self.subTest(value=bad):
                with self.assertRaises(ValueError):
                    modem._bound_window(bad)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    modem.max_payload_bytes_for_window(window_s=bad)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    modem.modulate_packet(b"AMP", amplitude=bad)  # type: ignore[arg-type]

        # Finite clamping behavior is preserved
        self.assertEqual(modem._bound_window(0.1), modem.MIN_WINDOW_S)
        self.assertEqual(modem._bound_window(10.0), modem.MAX_WINDOW_S)
        self.assertEqual(modem._bound_window(1.5), 1.5)


class TestSharedGatesValidationAdoption(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_ultrasonic_gates_test_")
        self.alsa_lock = os.path.join(self.tmpdir, "alsa_pcm0c8.lock")
        self.inst_lock = os.path.join(self.tmpdir, "ultrasonic_modem.lock")
        self.jsonl_path = os.path.join(self.tmpdir, "ultrasonic_modem.jsonl")
        self.sentinel = os.path.join(self.tmpdir, "spawned.sentinel")
        self.sentinel_bin = _write_executable(
            os.path.join(self.tmpdir, "sentinel_audio.py"),
            "#!/usr/bin/env python3\n"
            f"with open({self.sentinel!r}, 'w') as fh:\n"
            "    fh.write('spawned')\n",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_report(self, name: str, payload: dict) -> str:
        path = os.path.join(self.tmpdir, name)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        return path

    def test_load_profile_rejects_non_boolean_usable_flags(self) -> None:
        non_bool_usable_values = ["false", "true", "0", 1, 0, [1], {"ok": True}, None]

        for idx, bad_usable in enumerate(non_bool_usable_values):
            with self.subTest(case="passband_usable", usable=bad_usable):
                rpt = self._write_report(
                    f"pb_usable_{idx}.json",
                    {
                        "passband": {
                            "usable": bad_usable,
                            "recommended_sample_rate_hz": 48000,
                            "recommended_bfsk_hz": [19000.0, 20000.0],
                            "per_rate": {
                                "48000": {
                                    "rate_hz": 48000,
                                    "usable": bad_usable,
                                    "recommended_bfsk_hz": [19000.0, 20000.0],
                                }
                            },
                        }
                    },
                )
                prof_auto = modem.load_profile_from_sweep_report(
                    rpt, modulation=modem.MOD_BFSK, sample_rate=None
                )
                self.assertFalse(prof_auto["usable"])
                self.assertEqual(prof_auto["carriers_hz"], ())
                self.assertEqual(prof_auto["usable_rates_hz"], [])

                prof_48k = modem.load_profile_from_sweep_report(
                    rpt, modulation=modem.MOD_BFSK, sample_rate=48000
                )
                self.assertFalse(prof_48k["usable"])
                self.assertEqual(prof_48k["carriers_hz"], ())
                self.assertEqual(prof_48k["usable_rates_hz"], [])

            with self.subTest(case="legacy_passband_usable", usable=bad_usable):
                rpt_legacy = self._write_report(
                    f"legacy_usable_{idx}.json",
                    {
                        "passband": {
                            "usable": bad_usable,
                            "recommended_bfsk_hz": [19000.0, 20000.0],
                        }
                    },
                )
                prof_legacy = modem.load_profile_from_sweep_report(
                    rpt_legacy, modulation=modem.MOD_BFSK, sample_rate=48000
                )
                self.assertFalse(prof_legacy["usable"])
                self.assertEqual(prof_legacy["carriers_hz"], ())

        # Missing recommended_sample_rate_hz with non-boolean per_rate["48000"].usable
        rpt_no_rec = self._write_report(
            "no_rec_bad_default.json",
            {
                "passband": {
                    "usable": True,
                    "recommended_bfsk_hz": [19000.0, 20000.0],
                    "per_rate": {
                        "48000": {
                            "rate_hz": 48000,
                            "usable": "false",
                            "recommended_bfsk_hz": [19000.0, 20000.0],
                        }
                    },
                }
            },
        )
        prof_no_rec = modem.load_profile_from_sweep_report(
            rpt_no_rec, modulation=modem.MOD_BFSK, sample_rate=None
        )
        self.assertFalse(prof_no_rec["usable"])
        self.assertEqual(prof_no_rec["carriers_hz"], ())

        # Explicit sample_rate matching rec_rate when passband.usable is string "false"
        rpt_rec_only = self._write_report(
            "rec_only_str_false.json",
            {
                "passband": {
                    "usable": "false",
                    "recommended_sample_rate_hz": 48000,
                    "recommended_bfsk_hz": [19000.0, 20000.0],
                }
            },
        )
        prof_rec_only = modem.load_profile_from_sweep_report(
            rpt_rec_only, modulation=modem.MOD_BFSK, sample_rate=48000
        )
        self.assertFalse(prof_rec_only["usable"])
        self.assertEqual(prof_rec_only["carriers_hz"], ())

    def test_load_profile_and_stage2_resolve_reject_invalid_sample_rate(self) -> None:
        from unittest import mock

        missing_path = os.path.join(self.tmpdir, "does_not_exist.json")
        valid_path = self._write_report(
            "valid_sweep.json",
            {
                "passband": {
                    "usable": True,
                    "recommended_sample_rate_hz": 48000,
                    "recommended_bfsk_hz": [19000.0, 20000.0],
                    "per_rate": {
                        "48000": {
                            "rate_hz": 48000,
                            "usable": True,
                            "recommended_bfsk_hz": [19000.0, 20000.0],
                        }
                    },
                }
            },
        )

        bad_rates = [True, False, 0, -48000, 48000.5, float("nan"), float("inf"), "48000"]
        for bad_rate in bad_rates:
            with self.subTest(sample_rate=bad_rate):
                # Rejects even when no report exists on disk
                prof_missing = modem.load_profile_from_sweep_report(
                    missing_path, modulation=modem.MOD_BFSK, sample_rate=bad_rate  # type: ignore[arg-type]
                )
                self.assertFalse(prof_missing["usable"])
                self.assertIsNone(prof_missing["sample_rate_hz"])
                self.assertEqual(prof_missing["carriers_hz"], ())
                self.assertTrue(prof_missing["detail"])

                # Rejects when a valid report exists on disk
                prof_valid = modem.load_profile_from_sweep_report(
                    valid_path, modulation=modem.MOD_BFSK, sample_rate=bad_rate  # type: ignore[arg-type]
                )
                self.assertFalse(prof_valid["usable"])
                self.assertIsNone(prof_valid["sample_rate_hz"])
                self.assertEqual(prof_valid["carriers_hz"], ())

                # _resolve_stage2_profile fails closed both with and without explicit carriers
                r1, c1, err1 = modem._resolve_stage2_profile(
                    modulation=modem.MOD_BFSK,
                    carriers_hz=None,
                    sweep_report_path=missing_path,
                    sample_rate=bad_rate,  # type: ignore[arg-type]
                )
                self.assertIsNone(r1)
                self.assertIsNone(c1)
                self.assertIsNotNone(err1)
                self.assertIsNone(err1["requested_sample_rate_hz"])

                r2, c2, err2 = modem._resolve_stage2_profile(
                    modulation=modem.MOD_BFSK,
                    carriers_hz=(19000.0, 20000.0),
                    sweep_report_path=valid_path,
                    sample_rate=bad_rate,  # type: ignore[arg-type]
                )
                self.assertIsNone(r2)
                self.assertIsNone(c2)
                self.assertIsNotNone(err2)
                self.assertIsNone(err2["requested_sample_rate_hz"])

        # End-to-end TX/RX emit STANDBY_HF_UNUSABLE without spawning audio tools or acquiring ALSA lock
        with mock.patch.object(
            modem.acoustic_probe,
            "acquire_alsa_lock_nb",
            side_effect=AssertionError("ALSA_LOCK must not be acquired on invalid sample_rate"),
        ) as mock_alsa:
            tx_res = modem.transmit_packet(
                b"BAD-RATE",
                sweep_report_path=missing_path,
                sample_rate=True,  # type: ignore[arg-type]
                tinyplay_bin=self.sentinel_bin,
                alsa_lock=self.alsa_lock,
                lock_file=self.inst_lock,
                jsonl_path=self.jsonl_path,
                env={ENV_OPT_IN: "1"},
            )
            self.assertEqual(tx_res["status"], STANDBY_HF_UNUSABLE)
            self.assertTrue(tx_res["standby"])

            rx_res = modem.receive_packet(
                sweep_report_path=missing_path,
                sample_rate=-48000,
                tinycap_bin=self.sentinel_bin,
                alsa_lock=self.alsa_lock,
                lock_file=self.inst_lock,
                jsonl_path=self.jsonl_path,
                env={ENV_OPT_IN: "1"},
            )
            self.assertEqual(rx_res["status"], STANDBY_HF_UNUSABLE)
            self.assertTrue(rx_res["standby"])

            mock_alsa.assert_not_called()
            self.assertFalse(os.path.exists(self.sentinel))

    def test_per_rate_entry_rate_validation_excludes_booleans_and_fractionals_preserves_string_keys(
        self,
    ) -> None:
        rpt = self._write_report(
            "per_rate_types.json",
            {
                "passband": {
                    "usable": True,
                    "per_rate": {
                        "bool_entry": {"usable": True, "rate_hz": True},
                        "frac_entry": {"usable": True, "rate_hz": 48000.5},
                        "neg_entry": {"usable": True, "rate_hz": -48000},
                        "str_rate_entry": {"usable": True, "rate_hz": "48000"},
                        "96000": {
                            "usable": True,
                            "recommended_bfsk_hz": [19000.0, 20000.0],
                        },
                    },
                }
            },
        )
        prof = modem.load_profile_from_sweep_report(
            rpt, modulation=modem.MOD_BFSK, sample_rate=48000
        )
        self.assertFalse(prof["usable"])
        self.assertEqual(prof["usable_rates_hz"], [96000])

    def test_hf_sweep_carrier_selection_mapping_guards_and_strict_numeric_validation(
        self,
    ) -> None:
        # _extract_bin_rate_hz handles non-mappings and invalid rates safely
        for bad_entry in (
            "not-a-dict",
            None,
            123,
            [],
            {"rate_hz": True},
            {"rate_hz": False},
            {"rate_hz": 48000.5},
            {"rate_hz": 0},
            {"rate_hz": -48000},
            {"rate_hz": "48000"},
            {"metrics": {"sample_rate_hz": True}},
            {"metrics": {"sample_rate_hz": 48000.5}},
        ):
            self.assertIsNone(hf_sweep._extract_bin_rate_hz(bad_entry))  # type: ignore[arg-type]

        self.assertEqual(hf_sweep._extract_bin_rate_hz({"rate_hz": 48000}), 48000)
        self.assertEqual(
            hf_sweep._extract_bin_rate_hz({"metrics": {"sample_rate_hz": 96000}}), 96000
        )

        # Malformed entries must be safely skipped and never accepted or leak into legacy group
        malformed_bins = [
            "not-a-dict",
            None,
            42,
            # Boolean rate_hz
            {"status": "OK", "rate_hz": True, "tone_hz": 19000.0, "metrics": {"snr_db": 30.0}},
            {"status": "OK", "rate_hz": True, "tone_hz": 20000.0, "metrics": {"snr_db": 30.0}},
            # Fractional rate_hz
            {"status": "OK", "rate_hz": 48000.5, "tone_hz": 19000.0, "metrics": {"snr_db": 30.0}},
            {"status": "OK", "rate_hz": 48000.5, "tone_hz": 20000.0, "metrics": {"snr_db": 30.0}},
            # Boolean captured_sample_rate_hz
            {
                "status": "OK",
                "rate_hz": 48000,
                "captured_sample_rate_hz": True,
                "tone_hz": 19000.0,
                "metrics": {"snr_db": 30.0},
            },
            # Fractional captured_sample_rate_hz
            {
                "status": "OK",
                "rate_hz": 48000,
                "captured_sample_rate_hz": 48000.5,
                "tone_hz": 20000.0,
                "metrics": {"snr_db": 30.0},
            },
            # Boolean captured_channels / channels
            {
                "status": "OK",
                "rate_hz": 48000,
                "channels": 1,
                "captured_channels": True,
                "tone_hz": 19000.0,
                "metrics": {"snr_db": 30.0},
            },
            {
                "status": "OK",
                "rate_hz": 48000,
                "channels": True,
                "captured_channels": 1,
                "tone_hz": 20000.0,
                "metrics": {"snr_db": 30.0},
            },
            {
                "status": "OK",
                "rate_hz": 48000,
                "channels": 1.5,
                "tone_hz": 19500.0,
                "metrics": {"snr_db": 30.0},
            },
            # Boolean/string tone_hz and snr_db
            {
                "status": "OK",
                "rate_hz": 48000,
                "tone_hz": 19000.0,
                "metrics": {"snr_db": True},
            },
            {
                "status": "OK",
                "rate_hz": 48000,
                "tone_hz": "20000.0",
                "metrics": {"snr_db": 30.0},
            },
        ]

        res_malformed = hf_sweep.select_passband_carriers(malformed_bins)  # type: ignore[arg-type]
        self.assertFalse(res_malformed["usable"])
        self.assertEqual(res_malformed["recommended_bfsk_hz"], [])
        self.assertEqual(res_malformed["usable_bins"], [])

        group_res, _ = hf_sweep._select_carriers_for_rate_group(
            malformed_bins,  # type: ignore[arg-type]
            min_hz=hf_sweep.MODEM_PASSBAND_MIN_HZ,
            max_hz=hf_sweep.MODEM_PASSBAND_MAX_HZ,
            min_snr_db=hf_sweep.MIN_USABLE_SNR_DB,
            min_spacing_hz=hf_sweep.MIN_CARRIER_SPACING_HZ,
        )
        self.assertFalse(group_res["usable"])
        self.assertEqual(group_res["recommended_bfsk_hz"], [])

        # Legacy unlabeled bins (omitting rate_hz and metrics.sample_rate_hz) still work
        legacy_bins = [
            "not-a-dict",
            {"status": "OK", "tone_hz": 19000.0, "metrics": {"snr_db": 24.0}},
            {"status": "OK", "tone_hz": 20000.0, "metrics": {"snr_db": 26.0}},
        ]
        res_legacy = hf_sweep.select_passband_carriers(legacy_bins)  # type: ignore[arg-type]
        self.assertTrue(res_legacy["usable"])
        self.assertIsNone(res_legacy["recommended_sample_rate_hz"])
        self.assertEqual(res_legacy["recommended_bfsk_hz"], [19000.0, 20000.0])

    def test_hf_sweep_bound_window_rejects_non_finite_and_boolean(self) -> None:
        bad_values = [float("nan"), float("inf"), float("-inf"), True, False, "1.5"]
        for bad in bad_values:
            with self.subTest(window_s=bad):
                with self.assertRaises(ValueError):
                    hf_sweep._bound_window(bad)  # type: ignore[arg-type]

        self.assertEqual(hf_sweep._bound_window(0.1), hf_sweep.MIN_WINDOW_S)
        self.assertEqual(hf_sweep._bound_window(10.0), hf_sweep.MAX_WINDOW_S)
        self.assertEqual(hf_sweep._bound_window(1.5), 1.5)

    def test_hf_sweep_main_rejects_invalid_bounds_step_rates_and_window(self) -> None:
        from unittest import mock

        bad_argvs = [
            ["--start-hz=-inf"],
            ["--end-hz=inf"],
            ["--start-hz=nan"],
            ["--end-hz=nan"],
            ["--step-hz=nan"],
            ["--step-hz=inf"],
            ["--step-hz=0"],
            ["--step-hz=-500"],
            ["--start-hz=0"],
            ["--start-hz=-100"],
            ["--start-hz=22000", "--end-hz=16000"],
            ["--rates=0"],
            ["--rates=-48000"],
            ["--rates="],
            ["--rates=48000,abc"],
            ["--window=nan"],
            ["--window=inf"],
            ["--window=-inf"],
        ]

        with (
            mock.patch.object(
                hf_sweep,
                "run_hf_sweep",
                side_effect=AssertionError("run_hf_sweep must not be called on invalid CLI args"),
            ) as mock_run,
            mock.patch.object(hf_sweep.acoustic_probe, "install_signal_handlers"),
        ):
            for argv in bad_argvs:
                with self.subTest(argv=argv):
                    with self.assertRaises(ValueError):
                        hf_sweep.main(argv)
            mock_run.assert_not_called()

        # Verify subprocess execution fails cleanly without hanging when PYTHONPATH is unset
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        env.pop(ENV_OPT_IN, None)
        for cli_flag in ("--start-hz=-inf", "--end-hz=inf", "--step-hz=0", "--rates=0"):
            with self.subTest(subprocess_flag=cli_flag):
                proc = subprocess.run(
                    [
                        sys.executable,
                        str(REPO_ROOT / "deck" / "lab" / "ultrasonic_modem" / "hf_sweep.py"),
                        cli_flag,
                    ],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=10,
                    check=False,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("ValueError", proc.stderr)


if __name__ == "__main__":
    unittest.main()
