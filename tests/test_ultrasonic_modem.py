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
    STANDBY_HF_UNUSABLE,
    STANDBY_LOCK_CONTENDED,
    STANDBY_NO_BINARY,
    STANDBY_OPT_IN_REQUIRED,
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
            "import random, struct, sys, wave\n"
            "out = sys.argv[1]\n"
            "rate = int(sys.argv[sys.argv.index('-r') + 1])\n"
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


class TestUltrasonicModemGraduationGates(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ultrasonic_gates_test_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_gates_pending_fail_pass_and_soak_writer(self):
        from pathlib import Path
        from deck.lab.ultrasonic_modem import gates as um_gates
        from deck.lab.ultrasonic_modem import soak as um_soak

        out_dir = Path(self.tmpdir)

        # 1. Empty directory -> all Gates 1-3 PENDING, Gate 4 BLOCKED
        pending = um_gates.evaluate_all_gates(out_dir)
        self.assertFalse(pending["graduation_ready"])
        self.assertEqual([g["status"] for g in pending["gates"]], ["PENDING", "PENDING", "PENDING", "BLOCKED"])
        self.assertEqual(um_gates.main(["--out-dir", str(out_dir), "--json"]), 1)

        # 2. Failing capability, RX, and soak reports -> FAIL
        (out_dir / "hf_sweep_report.json").write_text(
            json.dumps({"status": "STANDBY_HF_UNUSABLE", "passband": {"usable": False, "usable_carriers_hz": []}}),
            encoding="utf-8",
        )
        (out_dir / "ultrasonic_modem.jsonl").write_text(
            json.dumps({"stage": "stage2_modem_rx", "status": "NO_VALID_PACKET", "decoded": False, "crc_ok": False}) + "\n",
            encoding="utf-8",
        )
        fail_soak = um_soak.run_soak(
            samples_count=2,
            interval_sec=0.0,
            out_dir=out_dir,
            sample_fn=lambda: (410.0, {"1:test": 410.0}),
            oom_fn=lambda: {"accessible": True, "oom_events": []},
            sleep_fn=lambda _: None,
        )
        self.assertEqual(fail_soak["status"], "FAIL")
        self.assertTrue((out_dir / "latest_soak.json").is_file())

        failed = um_gates.evaluate_all_gates(out_dir)
        self.assertFalse(failed["graduation_ready"])
        self.assertEqual([g["status"] for g in failed["gates"]], ["FAIL", "FAIL", "FAIL", "BLOCKED"])

        # 3. Passing sweep, CRC-verified RX packet, and 20-min soak -> PASS + READY
        (out_dir / "hf_sweep_report.json").write_text(
            json.dumps({"status": "OK", "passband": {"usable": True, "usable_carriers_hz": [19000.0, 20000.0]}}),
            encoding="utf-8",
        )
        (out_dir / "ultrasonic_modem.jsonl").write_text(
            json.dumps({"stage": "stage2_modem_rx", "status": "OK", "decoded": True, "crc_ok": True}) + "\n",
            encoding="utf-8",
        )
        pass_soak = um_soak.run_soak(
            samples_count=21,
            interval_sec=60.0,
            out_dir=out_dir,
            sample_fn=lambda: (125.5, {"1:test": 125.5}),
            oom_fn=lambda: {"accessible": True, "oom_events": []},
            sleep_fn=lambda _: None,
        )
        self.assertEqual(pass_soak["status"], "PASS")
        self.assertEqual(pass_soak["peak_total_rss_mb"], 125.5)
        self.assertEqual(pass_soak["new_oom_events"], [])

        passed = um_gates.evaluate_all_gates(out_dir)
        self.assertTrue(passed["graduation_ready"])
        self.assertEqual([g["status"] for g in passed["gates"]], ["PASS", "PASS", "PASS", "READY"])
        self.assertEqual(um_gates.main(["--out-dir", str(out_dir), "--json"]), 0)


if __name__ == "__main__":
    unittest.main()
