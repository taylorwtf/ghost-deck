#!/usr/bin/env python3
"""Offline unit tests for talk_ptt MAX_DUR/ALSA lock and lab acoustic_probe."""

import fcntl
import json
import math
import os
import random
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
LAB_DIR = os.path.join(DECK_DIR, "lab")
sys.path.insert(0, DECK_DIR)
sys.path.insert(0, LAB_DIR)

import talk_ptt  # noqa: E402
import acoustic_probe  # noqa: E402


def _write_executable(path, content):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _make_synthetic_wav(
    path,
    sample_rate=48000,
    duration_s=0.5,
    channels=1,
    tones=(),
    noise_amp=0.0,
    seed=42,
    ch1_silent=False,
):
    """Create a deterministic 16-bit PCM WAV fixture for unit tests."""
    rng = random.Random(seed)
    n_frames = int(round(sample_rate * duration_s))
    scale = 32767.0
    frames = []
    for i in range(n_frames):
        t = i / float(sample_rate)
        val = 0.0
        for freq_hz, amp in tones:
            val += amp * math.sin(2.0 * math.pi * freq_hz * t)
        if noise_amp > 0.0:
            val += rng.uniform(-noise_amp, noise_amp)
        val = max(-0.99, min(0.99, val))
        s0 = int(round(val * scale))
        if channels == 1:
            frames.append(s0)
        else:
            s1 = 0 if ch1_silent else s0
            frames.append(s0)
            frames.append(s1)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack("<%dh" % len(frames), *frames))
    return path


class TestTalkPttMaxDurAndLock(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_ptt_test_")
        self.orig = {
            "ALSA_LOCK": talk_ptt.ALSA_LOCK,
            "TALK_DIR": talk_ptt.TALK_DIR,
            "TALK_JSONL": talk_ptt.TALK_JSONL,
            "ALERTS": talk_ptt.ALERTS,
            "TINYCAP": talk_ptt.TINYCAP,
            "MAX_DUR": talk_ptt.MAX_DUR,
            "GAP": talk_ptt.GAP,
        }
        talk_ptt.ALSA_LOCK = os.path.join(self.tmpdir, "alsa_pcm0c8.lock")
        talk_ptt.TALK_DIR = os.path.join(self.tmpdir, "talk")
        talk_ptt.TALK_JSONL = os.path.join(self.tmpdir, "talk.jsonl")
        talk_ptt.ALERTS = os.path.join(self.tmpdir, "alerts.jsonl")
        talk_ptt.MAX_DUR = 60
        talk_ptt.GAP = 1.5

        self.stub_tinycap = _write_executable(
            os.path.join(self.tmpdir, "stub_tinycap.py"),
            "#!/usr/bin/env python3\n"
            "import signal, sys, time, wave\n"
            "out = sys.argv[1]\n"
            "running = True\n"
            "def on_int(s, f):\n"
            "    global running\n"
            "    running = False\n"
            "signal.signal(signal.SIGINT, on_int)\n"
            "with open(out + '.ready', 'w') as fh:\n"
            "    fh.write('ready')\n"
            "while running:\n"
            "    time.sleep(0.02)\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(1)\n"
            "    wf.setsampwidth(2)\n"
            "    wf.setframerate(16000)\n"
            "    wf.writeframes(b'\\x01\\x00' * 160)\n"
            "sys.exit(0)\n",
        )
        talk_ptt.TINYCAP = self.stub_tinycap
        talk_ptt.slots.clear()
        talk_ptt.cur_slot = 0
        talk_ptt.ts_active = False
        talk_ptt.fp_active = False
        talk_ptt.n_events = 0
        talk_ptt.touch_last = 0.0
        talk_ptt.active = False
        talk_ptt.rec_proc = None
        talk_ptt.rec_start = None
        talk_ptt.rec_start_mono = None
        talk_ptt.rec_path = None
        talk_ptt._release_alsa_lock()

    def tearDown(self):
        if talk_ptt.active or talk_ptt.rec_proc is not None:
            talk_ptt.stop_rec(9999.0, "teardown")
        talk_ptt._release_alsa_lock()
        talk_ptt.slots.clear()
        talk_ptt.cur_slot = 0
        talk_ptt.ts_active = False
        talk_ptt.fp_active = False
        talk_ptt.n_events = 0
        for k, v in self.orig.items():
            setattr(talk_ptt, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _wait_ready(self):
        ready_path = talk_ptt.rec_path + ".ready"
        deadline = time.monotonic() + 2.0
        while not os.path.exists(ready_path) and time.monotonic() < deadline:
            time.sleep(0.01)

    def _read_talk_records(self):
        with open(talk_ptt.TALK_JSONL, "r", encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def test_max_dur_enforced_even_when_touchscreen_held(self):
        talk_ptt.slots.add(0)
        talk_ptt.start_rec(1000.0)
        self.assertTrue(talk_ptt.active)

        # Wait until stub tinycap has installed its SIGINT handler
        ready_path = talk_ptt.rec_path + ".ready"
        deadline = time.monotonic() + 2.0
        while not os.path.exists(ready_path) and time.monotonic() < deadline:
            time.sleep(0.01)

        # Just under MAX_DUR: must stay active
        talk_ptt.check_timeouts(now=1059.9)
        self.assertTrue(talk_ptt.active)

        # At MAX_DUR: must stop with why='max-dur'
        talk_ptt.check_timeouts(now=1060.0)
        self.assertFalse(talk_ptt.active)
        self.assertIsNone(talk_ptt.rec_proc)
        self.assertIsNone(talk_ptt.alsa_lock_fh)

        with open(talk_ptt.TALK_JSONL, "r", encoding="utf-8") as fh:
            rec = json.loads(fh.readline())
        self.assertEqual(rec["type"], "talk")
        self.assertEqual(rec["why"], "max-dur")
        self.assertEqual(rec["dur"], 60.0)
        self.assertGreater(rec["wav_bytes"], 0)

        with open(talk_ptt.ALERTS, "r", encoding="utf-8") as fh:
            alert = json.loads(fh.readline())
        self.assertEqual(alert["type"], "talk")
        self.assertIn("ptt release (max-dur)", alert["detail"])

    def test_alsa_lock_blocks_lab_probe_while_ptt_active_and_releases_on_stop(self):
        talk_ptt.start_rec(2000.0)
        # Lab probe non-blocking lock check must see contention while PTT records
        lab_fh = acoustic_probe.acquire_alsa_lock_nb(talk_ptt.ALSA_LOCK)
        self.assertIsNone(lab_fh)

        talk_ptt.stop_rec(2001.5, "ts-up")
        # Once PTT stops, lab probe can acquire the shared lock
        lab_fh = acoustic_probe.acquire_alsa_lock_nb(talk_ptt.ALSA_LOCK)
        self.assertIsNotNone(lab_fh)
        acoustic_probe.release_alsa_lock(lab_fh)

    def test_alsa_lock_released_if_tinycap_spawn_fails(self):
        talk_ptt.TINYCAP = os.path.join(self.tmpdir, "does_not_exist_tinycap")
        with self.assertRaises(FileNotFoundError):
            talk_ptt.start_rec(3000.0)
        self.assertFalse(talk_ptt.active)
        self.assertIsNone(talk_ptt.alsa_lock_fh)

        lab_fh = acoustic_probe.acquire_alsa_lock_nb(talk_ptt.ALSA_LOCK)
        self.assertIsNotNone(lab_fh)
        acoustic_probe.release_alsa_lock(lab_fh)

    def _wait_for_file(self, path, timeout_s=3.0):
        deadline = time.monotonic() + timeout_s
        while not os.path.exists(path) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(os.path.exists(path), f"Timed out waiting for {path}")

    def test_start_rec_millisecond_naming_and_collision_fallback(self):
        talk_ptt.start_rec(1700000000.12)
        path_1 = talk_ptt.rec_path
        self.assertEqual(os.path.basename(path_1), "talk_1700000000_120.wav")
        self._wait_for_file(path_1 + ".ready")
        talk_ptt.stop_rec(1700000000.40, "ts-up")

        talk_ptt.start_rec(1700000000.89)
        path_2 = talk_ptt.rec_path
        self.assertEqual(os.path.basename(path_2), "talk_1700000000_890.wav")
        self._wait_for_file(path_2 + ".ready")
        talk_ptt.stop_rec(1700000000.95, "ts-up")

        # Repeated calls at identical timestamp must append counter suffix instead of overwriting
        talk_ptt.start_rec(1700000000.12)
        path_3 = talk_ptt.rec_path
        self.assertEqual(os.path.basename(path_3), "talk_1700000000_120_1.wav")
        self._wait_for_file(path_3 + ".ready")
        talk_ptt.stop_rec(1700000000.50, "ts-up")

        talk_ptt.start_rec(1700000000.12)
        path_4 = talk_ptt.rec_path
        self.assertEqual(os.path.basename(path_4), "talk_1700000000_120_2.wav")
        self._wait_for_file(path_4 + ".ready")
        talk_ptt.stop_rec(1700000000.60, "ts-up")

        self.assertEqual(len({path_1, path_2, path_3, path_4}), 4)
        for p in (path_1, path_2, path_3, path_4):
            self.assertTrue(os.path.exists(p))
            self.assertGreater(os.path.getsize(p), 0)

        with open(talk_ptt.TALK_JSONL, "r", encoding="utf-8") as fh:
            records = [json.loads(line) for line in fh if line.strip()]
        self.assertEqual([r["wav"] for r in records], [path_1, path_2, path_3, path_4])

    def test_sigterm_during_active_recording_exits_cleanly_and_releases_resources(self):
        lock_path = os.path.join(self.tmpdir, "talk_ptt.lock")
        alsa_lock = os.path.join(self.tmpdir, "alsa_pcm0c8.lock")
        talk_dir = os.path.join(self.tmpdir, "talk_sigterm")
        talk_jsonl = os.path.join(self.tmpdir, "talk_sigterm.jsonl")
        alerts_jsonl = os.path.join(self.tmpdir, "alerts_sigterm.jsonl")
        tinycap_pid_file = os.path.join(self.tmpdir, "tinycap.pid")
        fifo_path = os.path.join(self.tmpdir, "event1.fifo")
        os.mkfifo(fifo_path)

        stub_tinycap = _write_executable(
            os.path.join(self.tmpdir, "stub_tinycap_sigterm.py"),
            "#!/usr/bin/env python3\n"
            "import os, signal, sys, time, wave\n"
            "out = sys.argv[1]\n"
            "running = True\n"
            "def on_int(s, f):\n"
            "    global running\n"
            "    running = False\n"
            "signal.signal(signal.SIGINT, on_int)\n"
            f"with open({tinycap_pid_file!r}, 'w', encoding='utf-8') as fh:\n"
            "    fh.write(str(os.getpid()))\n"
            "while running:\n"
            "    time.sleep(0.02)\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(1)\n"
            "    wf.setsampwidth(2)\n"
            "    wf.setframerate(16000)\n"
            "    wf.writeframes(b'\\x01\\x00' * 160)\n"
            "sys.exit(0)\n",
        )

        runner_code = (
            "import os, sys\n"
            f"sys.path.insert(0, {DECK_DIR!r})\n"
            "import talk_ptt\n"
            f"talk_ptt.LOCK = {lock_path!r}\n"
            f"talk_ptt.ALSA_LOCK = {alsa_lock!r}\n"
            f"talk_ptt.TALK_DIR = {talk_dir!r}\n"
            f"talk_ptt.TALK_JSONL = {talk_jsonl!r}\n"
            f"talk_ptt.ALERTS = {alerts_jsonl!r}\n"
            f"talk_ptt.TINYCAP = {stub_tinycap!r}\n"
            "_orig_open_node = talk_ptt.open_node\n"
            "def _patched_open_node(path):\n"
            "    if path == '/dev/input/event1':\n"
            f"        return _orig_open_node({fifo_path!r})\n"
            "    raise OSError('disabled in test')\n"
            "talk_ptt.open_node = _patched_open_node\n"
            "talk_ptt.main()\n"
        )

        proc = subprocess.Popen(
            [sys.executable, "-c", runner_code],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        fifo_w = None
        try:
            # Wait for talk_ptt to open the FIFO for reading, then send a touch-down event
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                try:
                    wfd = os.open(fifo_path, os.O_WRONLY | os.O_NONBLOCK)
                    fifo_w = os.fdopen(wfd, "wb", buffering=0)
                    break
                except OSError:
                    time.sleep(0.02)
            self.assertIsNotNone(fifo_w, "talk_ptt did not open test input FIFO")

            # ABS_MT_TRACKING_ID (typ=3, code=57, val=1) starts recording
            fifo_w.write(talk_ptt.EVT.pack(0, 0, 3, talk_ptt.TRACKING_ID, 1))
            self._wait_for_file(tinycap_pid_file, timeout_s=3.0)

            with open(tinycap_pid_file, "r", encoding="utf-8") as fh:
                tinycap_pid = int(fh.read().strip())

            # Confirm ALSA lock is held while recording is active
            self.assertIsNone(acoustic_probe.acquire_alsa_lock_nb(alsa_lock))

            # Send SIGTERM just like deck_supervisor low-battery shedding
            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=10)
            self.assertEqual(rc, 0, f"talk_ptt exited with {rc}, stderr={proc.stderr.read().decode()}")

            # Stub tinycap child process must no longer be alive
            with self.assertRaises(ProcessLookupError):
                os.kill(tinycap_pid, 0)

            # ALSA lock must be immediately acquirable by acoustic_probe
            lab_fh = acoustic_probe.acquire_alsa_lock_nb(alsa_lock)
            self.assertIsNotNone(lab_fh)
            acoustic_probe.release_alsa_lock(lab_fh)

            # Daemon lockfile must also be released
            daemon_lf = talk_ptt.acquire_lock(lock_path)
            self.assertIsNotNone(daemon_lf)
            fcntl.flock(daemon_lf, fcntl.LOCK_UN)
            daemon_lf.close()

            # Verify talk.jsonl contains shutdown record with non-empty WAV
            with open(talk_jsonl, "r", encoding="utf-8") as fh:
                talk_recs = [json.loads(line) for line in fh if line.strip()]
            shutdown_recs = [r for r in talk_recs if r.get("type") == "talk"]
            self.assertEqual(len(shutdown_recs), 1)
            rec = shutdown_recs[0]
            self.assertEqual(rec["why"], "shutdown")
            self.assertGreater(rec["wav_bytes"], 0)
            self.assertTrue(os.path.exists(rec["wav"]))

            # Verify alerts.jsonl contains matching release entry
            with open(alerts_jsonl, "r", encoding="utf-8") as fh:
                alerts = [json.loads(line) for line in fh if line.strip()]
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0]["type"], "talk")
            self.assertIn("ptt release (shutdown)", alerts[0]["detail"])
        finally:
            if fifo_w is not None:
                try:
                    fifo_w.close()
                except OSError:
                    pass
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)
            proc.stdout.close()
            proc.stderr.close()

    def test_stop_rec_clears_slots_and_source_flags_on_normal_and_early_return(self):
        # Early-return path (rec_proc is None)
        talk_ptt.slots.update({0, 1})
        talk_ptt.cur_slot = 1
        talk_ptt.ts_active = True
        talk_ptt.fp_active = True
        talk_ptt.active = True
        talk_ptt.rec_proc = None

        talk_ptt.stop_rec(4000.0, "early-reset")
        self.assertEqual(talk_ptt.slots, set())
        self.assertEqual(talk_ptt.cur_slot, 0)
        self.assertFalse(talk_ptt.ts_active)
        self.assertFalse(talk_ptt.fp_active)
        self.assertFalse(talk_ptt.active)
        self.assertIsNone(talk_ptt.alsa_lock_fh)

        # Normal finally path
        talk_ptt.handle_event(talk_ptt.TS_NODE, (talk_ptt.EV_ABS, talk_ptt.ABS_MT_SLOT, 2), now=4010.0)
        talk_ptt.handle_event(talk_ptt.TS_NODE, (talk_ptt.EV_ABS, talk_ptt.TRACKING_ID, 7), now=4010.0)
        self.assertTrue(talk_ptt.active)
        self.assertEqual(talk_ptt.slots, {2})
        self.assertEqual(talk_ptt.cur_slot, 2)
        self.assertTrue(talk_ptt.ts_active)
        self._wait_ready()

        talk_ptt.stop_rec(4011.0, "ts-up")
        self.assertEqual(talk_ptt.slots, set())
        self.assertEqual(talk_ptt.cur_slot, 0)
        self.assertFalse(talk_ptt.ts_active)
        self.assertFalse(talk_ptt.fp_active)
        self.assertFalse(talk_ptt.active)
        self.assertIsNone(talk_ptt.alsa_lock_fh)

    def test_max_dur_clears_slots_and_allows_subsequent_fp_gap_release(self):
        # Touchscreen press starts recording on slot 0 and never sends lift
        talk_ptt.handle_event(talk_ptt.TS_NODE, (talk_ptt.EV_ABS, talk_ptt.TRACKING_ID, 1), now=100.0)
        self.assertTrue(talk_ptt.active)
        self.assertEqual(talk_ptt.slots, {0})
        self.assertTrue(talk_ptt.ts_active)
        self._wait_ready()

        # MAX_DUR timeout stops recording and clears stale slot/source state
        talk_ptt.check_timeouts(now=161.0)
        self.assertFalse(talk_ptt.active)
        self.assertEqual(talk_ptt.slots, set())
        self.assertEqual(talk_ptt.cur_slot, 0)
        self.assertFalse(talk_ptt.ts_active)
        self.assertFalse(talk_ptt.fp_active)
        self.assertIsNone(talk_ptt.alsa_lock_fh)

        # Subsequent fingerprint press must stop via fp-gap after GAP seconds, not MAX_DUR
        talk_ptt.handle_event(talk_ptt.FP_NODE, (1, 102, 1), now=200.0)
        self.assertTrue(talk_ptt.active)
        self.assertTrue(talk_ptt.fp_active)
        self.assertFalse(talk_ptt.ts_active)
        self._wait_ready()

        talk_ptt.check_timeouts(now=201.4)
        self.assertTrue(talk_ptt.active)

        talk_ptt.check_timeouts(now=201.5)
        self.assertFalse(talk_ptt.active)
        self.assertEqual(talk_ptt.slots, set())
        self.assertFalse(talk_ptt.fp_active)
        self.assertIsNone(talk_ptt.alsa_lock_fh)

        lab_fh = acoustic_probe.acquire_alsa_lock_nb(talk_ptt.ALSA_LOCK)
        self.assertIsNotNone(lab_fh)
        acoustic_probe.release_alsa_lock(lab_fh)

        recs = self._read_talk_records()
        self.assertEqual([r["why"] for r in recs], ["max-dur", "fp-gap"])

    def test_syn_dropped_clears_slots_stops_touch_only_and_allows_fp_gap(self):
        talk_ptt.handle_event(talk_ptt.TS_NODE, (talk_ptt.EV_ABS, talk_ptt.ABS_MT_SLOT, 1), now=300.0)
        talk_ptt.handle_event(talk_ptt.TS_NODE, (talk_ptt.EV_ABS, talk_ptt.TRACKING_ID, 42), now=300.0)
        self.assertTrue(talk_ptt.active)
        self.assertEqual(talk_ptt.slots, {1})
        self.assertEqual(talk_ptt.cur_slot, 1)
        self.assertTrue(talk_ptt.ts_active)
        self._wait_ready()

        # Kernel input queue overflow on /dev/input/event1
        talk_ptt.handle_event(talk_ptt.TS_NODE, (talk_ptt.EV_SYN, talk_ptt.SYN_DROPPED, 0), now=302.0)
        self.assertFalse(talk_ptt.active)
        self.assertEqual(talk_ptt.slots, set())
        self.assertEqual(talk_ptt.cur_slot, 0)
        self.assertFalse(talk_ptt.ts_active)
        self.assertIsNone(talk_ptt.alsa_lock_fh)

        lab_fh = acoustic_probe.acquire_alsa_lock_nb(talk_ptt.ALSA_LOCK)
        self.assertIsNotNone(lab_fh)
        acoustic_probe.release_alsa_lock(lab_fh)

        # Subsequent fingerprint press releases cleanly via fp-gap
        talk_ptt.handle_event(talk_ptt.FP_NODE, (1, 102, 1), now=310.0)
        self.assertTrue(talk_ptt.active)
        self._wait_ready()
        talk_ptt.check_timeouts(now=311.5)
        self.assertFalse(talk_ptt.active)
        self.assertIsNone(talk_ptt.alsa_lock_fh)

        recs = self._read_talk_records()
        self.assertEqual([r["why"] for r in recs], ["ts-drop", "fp-gap"])

    def test_syn_dropped_preserves_active_fingerprint_recording_until_fp_gap(self):
        # Touch starts recording, then fingerprint also activates
        talk_ptt.handle_event(talk_ptt.TS_NODE, (talk_ptt.EV_ABS, talk_ptt.TRACKING_ID, 1), now=400.0)
        self._wait_ready()
        talk_ptt.handle_event(talk_ptt.FP_NODE, (1, 102, 1), now=401.0)
        self.assertTrue(talk_ptt.ts_active)
        self.assertTrue(talk_ptt.fp_active)

        # SYN_DROPPED clears touch state without stopping fingerprint recording
        talk_ptt.handle_event(talk_ptt.TS_NODE, (talk_ptt.EV_SYN, talk_ptt.SYN_DROPPED, 0), now=401.2)
        self.assertTrue(talk_ptt.active)
        self.assertEqual(talk_ptt.slots, set())
        self.assertEqual(talk_ptt.cur_slot, 0)
        self.assertFalse(talk_ptt.ts_active)
        self.assertTrue(talk_ptt.fp_active)

        # Fingerprint silence past GAP releases recording via fp-gap
        talk_ptt.check_timeouts(now=402.5)
        self.assertFalse(talk_ptt.active)
        self.assertFalse(talk_ptt.fp_active)
        self.assertIsNone(talk_ptt.alsa_lock_fh)

        recs = self._read_talk_records()
        self.assertEqual([r["why"] for r in recs], ["fp-gap"])

    def test_touchscreen_single_and_multifinger_press_and_release(self):
        # Single-finger press and release
        talk_ptt.handle_event(talk_ptt.TS_NODE, (talk_ptt.EV_ABS, talk_ptt.TRACKING_ID, 10), now=500.0)
        self.assertTrue(talk_ptt.active)
        self._wait_ready()
        talk_ptt.handle_event(talk_ptt.TS_NODE, (talk_ptt.EV_ABS, talk_ptt.TRACKING_ID, -1), now=501.0)
        self.assertFalse(talk_ptt.active)
        self.assertEqual(talk_ptt.slots, set())
        self.assertFalse(talk_ptt.ts_active)

        # Multi-finger hold: releasing first finger keeps recording until last finger lifts
        talk_ptt.handle_event(talk_ptt.TS_NODE, (talk_ptt.EV_ABS, talk_ptt.ABS_MT_SLOT, 0), now=510.0)
        talk_ptt.handle_event(talk_ptt.TS_NODE, (talk_ptt.EV_ABS, talk_ptt.TRACKING_ID, 20), now=510.0)
        self._wait_ready()
        talk_ptt.handle_event(talk_ptt.TS_NODE, (talk_ptt.EV_ABS, talk_ptt.ABS_MT_SLOT, 1), now=510.2)
        talk_ptt.handle_event(talk_ptt.TS_NODE, (talk_ptt.EV_ABS, talk_ptt.TRACKING_ID, 21), now=510.2)
        self.assertEqual(talk_ptt.slots, {0, 1})

        # Lift slot 0 -> still recording
        talk_ptt.handle_event(talk_ptt.TS_NODE, (talk_ptt.EV_ABS, talk_ptt.ABS_MT_SLOT, 0), now=510.5)
        talk_ptt.handle_event(talk_ptt.TS_NODE, (talk_ptt.EV_ABS, talk_ptt.TRACKING_ID, -1), now=510.5)
        self.assertTrue(talk_ptt.active)
        self.assertEqual(talk_ptt.slots, {1})
        self.assertTrue(talk_ptt.ts_active)

        # Lift slot 1 -> stops with ts-up
        talk_ptt.handle_event(talk_ptt.TS_NODE, (talk_ptt.EV_ABS, talk_ptt.ABS_MT_SLOT, 1), now=511.0)
        talk_ptt.handle_event(talk_ptt.TS_NODE, (talk_ptt.EV_ABS, talk_ptt.TRACKING_ID, -1), now=511.0)
        self.assertFalse(talk_ptt.active)
        self.assertEqual(talk_ptt.slots, set())
        self.assertFalse(talk_ptt.ts_active)
        self.assertIsNone(talk_ptt.alsa_lock_fh)

        recs = self._read_talk_records()
        self.assertEqual([r["why"] for r in recs], ["ts-up", "ts-up"])

    def test_backward_and_forward_wall_clock_steps_preserve_max_dur_gap_and_dur(self):
        from unittest import mock

        wall = [1700000000.0]
        mono = [100.0]

        with (
            mock.patch.object(talk_ptt.time, "time", side_effect=lambda: wall[0]),
            mock.patch.object(talk_ptt.time, "monotonic", side_effect=lambda: mono[0]),
        ):
            # 1. Backward 3600s SNTP step during held touchscreen recording
            talk_ptt.handle_event(talk_ptt.TS_NODE, (talk_ptt.EV_ABS, talk_ptt.TRACKING_ID, 1))
            self.assertTrue(talk_ptt.active)
            self._wait_ready()

            wall[0] -= 3600.0  # backward wall-clock jump
            mono[0] = 159.9
            talk_ptt.check_timeouts()
            self.assertTrue(talk_ptt.active)

            mono[0] = 160.0
            talk_ptt.check_timeouts()
            self.assertFalse(talk_ptt.active)

            # 2. Backward 3600s SNTP step during fingerprint GAP window
            wall[0] = 1700001000.0
            mono[0] = 200.0
            talk_ptt.handle_event(talk_ptt.FP_NODE, (1, 102, 1))
            self.assertTrue(talk_ptt.active)
            self._wait_ready()

            wall[0] -= 3600.0
            mono[0] = 201.4
            talk_ptt.check_timeouts()
            self.assertTrue(talk_ptt.active)

            mono[0] = 201.5
            talk_ptt.check_timeouts()
            self.assertFalse(talk_ptt.active)

            # 3. Forward 3600s wall-clock jump must not prematurely trip MAX_DUR
            wall[0] = 1700002000.0
            mono[0] = 300.0
            talk_ptt.handle_event(talk_ptt.TS_NODE, (talk_ptt.EV_ABS, talk_ptt.TRACKING_ID, 2))
            self.assertTrue(talk_ptt.active)
            self._wait_ready()

            wall[0] += 3600.0
            mono[0] = 301.25
            talk_ptt.check_timeouts()
            self.assertTrue(talk_ptt.active)

            talk_ptt.handle_event(talk_ptt.TS_NODE, (talk_ptt.EV_ABS, talk_ptt.TRACKING_ID, -1))
            self.assertFalse(talk_ptt.active)

        recs = self._read_talk_records()
        self.assertEqual([r["why"] for r in recs], ["max-dur", "fp-gap", "ts-up"])
        self.assertEqual(recs[0]["dur"], 60.0)
        self.assertEqual(recs[0]["ts"], 1700000000.0)
        self.assertEqual(recs[0]["ts_end"], 1699996400.0)
        self.assertEqual(recs[1]["dur"], 1.5)
        self.assertEqual(recs[2]["dur"], 1.25)
        for rec in recs:
            self.assertGreaterEqual(rec["dur"], 0.0)

    def test_preempts_real_acoustic_probe_and_starts_recording_within_deadline(self):
        probe_out = os.path.join(self.tmpdir, "probe_out.json")
        probe_cap_pid = os.path.join(self.tmpdir, "probe_tinycap.pid")
        probe_tinycap = _write_executable(
            os.path.join(self.tmpdir, "probe_stub_tinycap.py"),
            "#!/usr/bin/env python3\n"
            "import os, signal, sys, time\n"
            "out = sys.argv[1]\n"
            "running = True\n"
            "def on_stop(s, f):\n"
            "    global running\n"
            "    running = False\n"
            "signal.signal(signal.SIGINT, on_stop)\n"
            "signal.signal(signal.SIGTERM, on_stop)\n"
            f"with open({probe_cap_pid!r}, 'w', encoding='utf-8') as fh:\n"
            "    fh.write(str(os.getpid()))\n"
            "with open(out + '.ready', 'w', encoding='utf-8') as fh:\n"
            "    fh.write('ready')\n"
            "while running:\n"
            "    time.sleep(0.01)\n"
            "sys.exit(0)\n",
        )
        probe_script = os.path.join(LAB_DIR, "acoustic_probe.py")
        probe_proc = subprocess.Popen(
            [
                sys.executable,
                probe_script,
                "--rates",
                "48000",
                "--channels",
                "1",
                "--window",
                "2.0",
                "--tinycap",
                probe_tinycap,
                "--lock",
                talk_ptt.ALSA_LOCK,
                "--output",
                probe_out,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            # Wait until acoustic_probe has acquired ALSA_LOCK and spawned tinycap
            self._wait_for_file(probe_cap_pid, timeout_s=5.0)
            with open(probe_cap_pid, "r", encoding="utf-8") as fh:
                cap_pid = int(fh.read().strip())
            with open(talk_ptt.ALSA_LOCK, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read().strip(), f"acoustic_probe:{probe_proc.pid}")

            t0 = time.monotonic()
            started = talk_ptt.start_rec()
            elapsed = time.monotonic() - t0

            self.assertTrue(started)
            self.assertTrue(talk_ptt.active)
            self.assertLess(elapsed, 0.75)
            with open(talk_ptt.ALSA_LOCK, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read().strip(), f"talk_ptt:{os.getpid()}")

            rc = probe_proc.wait(timeout=5)
            self.assertEqual(rc, 0, msg=probe_proc.stderr.read().decode("utf-8", "ignore"))

            # Probe must exit with STANDBY_ALSA_BUSY and zero orphaned children
            with open(probe_out, "r", encoding="utf-8") as fh:
                probe_report = json.load(fh)
            self.assertEqual(probe_report["status"], acoustic_probe.STANDBY_ALSA_BUSY)
            with self.assertRaises(ProcessLookupError):
                os.kill(cap_pid, 0)
        finally:
            if talk_ptt.active or talk_ptt.rec_proc is not None:
                talk_ptt.stop_rec(time.time(), "test-cleanup")
            if probe_proc.poll() is None:
                probe_proc.kill()
                probe_proc.wait(timeout=2)
            probe_proc.stdout.close()
            probe_proc.stderr.close()

    def test_unrelated_alsa_lock_holder_is_not_signaled_and_does_not_stall(self):
        ready_file = os.path.join(self.tmpdir, "holder.ready")
        holder_code = (
            "import fcntl, os, sys, time\n"
            "fh = open(sys.argv[1], 'w+', encoding='utf-8')\n"
            "fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "fh.write(f'acoustic_probe:{os.getpid()}\\n')\n"
            "fh.flush()\n"
            "open(sys.argv[2], 'w', encoding='utf-8').write('ok')\n"
            "time.sleep(10)\n"
        )
        holder_proc = subprocess.Popen(
            [sys.executable, "-c", holder_code, talk_ptt.ALSA_LOCK, ready_file],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        orig_timeout = talk_ptt.ALSA_LOCK_TIMEOUT
        try:
            self._wait_for_file(ready_file, timeout_s=3.0)
            talk_ptt.ALSA_LOCK_TIMEOUT = 0.15

            t0 = time.monotonic()
            talk_ptt.handle_event(talk_ptt.TS_NODE, (talk_ptt.EV_ABS, talk_ptt.TRACKING_ID, 1))
            elapsed = time.monotonic() - t0

            self.assertFalse(talk_ptt.active)
            self.assertIsNone(talk_ptt.alsa_lock_fh)
            self.assertEqual(talk_ptt.slots, set())
            self.assertLess(elapsed, 0.5)
            # Unrelated process (python -c) must NOT have been signaled
            self.assertIsNone(holder_proc.poll())

            with open(talk_ptt.ALERTS, "r", encoding="utf-8") as fh:
                alerts = [json.loads(line) for line in fh if line.strip()]
            self.assertEqual(len(alerts), 1)
            self.assertIn("alsa lock busy", alerts[0]["detail"])
            self.assertIn("preempt_sent=False", alerts[0]["detail"])
        finally:
            talk_ptt.ALSA_LOCK_TIMEOUT = orig_timeout
            if holder_proc.poll() is None:
                holder_proc.kill()
                holder_proc.wait(timeout=2)


class TestAcousticProbeStandbyAndCleanup(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_probe_test_")
        self.lock_path = os.path.join(self.tmpdir, "alsa_pcm0c8.lock")
        self.out_path = os.path.join(self.tmpdir, "lab_acoustic.json")
        acoustic_probe.reset_stop_flag()

    def tearDown(self):
        acoustic_probe.reset_stop_flag()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_standby_no_binary_when_tinycap_missing(self):
        res = acoustic_probe.run_probe_suite(
            rates=(48000,),
            channels=(1,),
            window_s=0.1,
            tinycap_bin=os.path.join(self.tmpdir, "missing_tinycap"),
            alsa_lock=self.lock_path,
            out_path=self.out_path,
        )
        self.assertEqual(res["status"], acoustic_probe.STANDBY_NO_BINARY)
        self.assertEqual(res["probes"][0]["status"], acoustic_probe.STANDBY_NO_BINARY)
        self.assertIsNone(res["probes"][0]["spectrum"])
        self.assertEqual(res["probes"][0]["non_zero_frames"], 0)
        self.assertTrue(os.path.exists(self.out_path))

    def test_standby_no_binary_when_tinyplay_missing_in_active_mode(self):
        stub_cap = _write_executable(
            os.path.join(self.tmpdir, "stub_cap.py"),
            "#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n",
        )
        res = acoustic_probe.run_capture_probe(
            rate=48000,
            channels=1,
            window_s=0.1,
            tinycap_bin=stub_cap,
            tinyplay_bin=os.path.join(self.tmpdir, "missing_tinyplay"),
            alsa_lock=self.lock_path,
            active_mode=True,
        )
        self.assertEqual(res["status"], acoustic_probe.STANDBY_NO_BINARY)
        self.assertIsNone(res["spectrum"])

    def test_standby_alsa_busy_when_lock_contended(self):
        stub_cap = _write_executable(
            os.path.join(self.tmpdir, "stub_cap.py"),
            "#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n",
        )
        holder = open(self.lock_path, "a+")
        try:
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            res = acoustic_probe.run_probe_suite(
                rates=(48000, 96000),
                channels=(1, 2),
                window_s=0.1,
                tinycap_bin=stub_cap,
                alsa_lock=self.lock_path,
                out_path=self.out_path,
            )
            self.assertEqual(res["status"], acoustic_probe.STANDBY_ALSA_BUSY)
            for p in res["probes"]:
                self.assertEqual(p["status"], acoustic_probe.STANDBY_ALSA_BUSY)
                self.assertIsNone(p["spectrum"])
                self.assertEqual(p["n_frames"], 0)
        finally:
            fcntl.flock(holder, fcntl.LOCK_UN)
            holder.close()

    def test_standby_unsupported_rate_on_nonzero_tinycap_exit(self):
        fail_cap = _write_executable(
            os.path.join(self.tmpdir, "fail_cap.py"),
            "#!/usr/bin/env python3\nimport sys\nsys.exit(2)\n",
        )
        res = acoustic_probe.run_capture_probe(
            rate=96000,
            channels=2,
            window_s=0.25,
            tinycap_bin=fail_cap,
            alsa_lock=self.lock_path,
        )
        self.assertEqual(res["status"], acoustic_probe.STANDBY_UNSUPPORTED_RATE)
        self.assertEqual(res["returncode"], 2)
        self.assertFalse(res["clean_sigint_exit"])
        self.assertIsNone(res["spectrum"])
        self.assertEqual(res["non_zero_frames"], 0)

    def test_standby_unsupported_rate_on_all_zero_pcm(self):
        zero_cap = _write_executable(
            os.path.join(self.tmpdir, "zero_cap.py"),
            "#!/usr/bin/env python3\n"
            "import signal, sys, wave\n"
            "out = sys.argv[1]\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(1)\n"
            "    wf.setsampwidth(2)\n"
            "    wf.setframerate(48000)\n"
            "    wf.writeframes(b'\\x00\\x00' * 4096)\n"
            "sys.exit(0)\n",
        )
        res = acoustic_probe.run_capture_probe(
            rate=48000,
            channels=1,
            window_s=0.25,
            tinycap_bin=zero_cap,
            alsa_lock=self.lock_path,
        )
        self.assertEqual(res["status"], acoustic_probe.STANDBY_UNSUPPORTED_RATE)
        self.assertEqual(res["n_frames"], 4096)
        self.assertEqual(res["non_zero_frames"], 0)
        self.assertIsNone(res["spectrum"])

    def test_hung_tinycap_is_killed_and_lock_released(self):
        pid_file = os.path.join(self.tmpdir, "hung.pid")
        hung_cap = _write_executable(
            os.path.join(self.tmpdir, "hung_cap.py"),
            "#!/usr/bin/env python3\n"
            "import os, signal, sys, time\n"
            "out = sys.argv[1]\n"
            "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            f"with open({pid_file!r}, 'w') as fh:\n"
            "    fh.write(str(os.getpid()))\n"
            "with open(out + '.ready', 'w') as fh:\n"
            "    fh.write('ready')\n"
            "while True:\n"
            "    time.sleep(1)\n",
        )
        res = acoustic_probe.run_capture_probe(
            rate=48000,
            channels=1,
            window_s=0.2,
            tinycap_bin=hung_cap,
            alsa_lock=self.lock_path,
        )
        self.assertEqual(res["status"], acoustic_probe.STANDBY_UNSUPPORTED_RATE)
        self.assertFalse(res["clean_sigint_exit"])
        # Verify child process was killed (not orphaned)
        if os.path.exists(pid_file):
            with open(pid_file, "r", encoding="utf-8") as fh:
                pid = int(fh.read().strip())
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
        # Verify ALSA lock was released
        fh = acoustic_probe.acquire_alsa_lock_nb(self.lock_path)
        self.assertIsNotNone(fh)
        acoustic_probe.release_alsa_lock(fh)

    def test_stop_signal_yields_immediately(self):
        acoustic_probe._handle_stop_signal(15, None)
        stub_cap = _write_executable(
            os.path.join(self.tmpdir, "stub_cap.py"),
            "#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n",
        )
        res = acoustic_probe.run_capture_probe(
            rate=48000,
            channels=1,
            window_s=1.5,
            tinycap_bin=stub_cap,
            alsa_lock=self.lock_path,
        )
        self.assertEqual(res["status"], acoustic_probe.STANDBY_ALSA_BUSY)

    def test_slow_starting_tinycap_waits_for_readiness_before_sigint(self):
        slow_cap = _write_executable(
            os.path.join(self.tmpdir, "slow_cap.py"),
            "#!/usr/bin/env python3\n"
            "import math, signal, struct, sys, time, wave\n"
            "out = sys.argv[1]\n"
            "rate = int(sys.argv[sys.argv.index('-r') + 1])\n"
            "time.sleep(0.25)\n"
            "running = True\n"
            "def on_int(s, f):\n"
            "    global running\n"
            "    running = False\n"
            "signal.signal(signal.SIGINT, on_int)\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(1)\n"
            "    wf.setsampwidth(2)\n"
            "    wf.setframerate(rate)\n"
            "    wf.writeframes(b'')\n"
            "while running:\n"
            "    time.sleep(0.01)\n"
            "n = int(rate * 0.1)\n"
            "buf = [int(round(0.35 * 32767 * math.sin(2*math.pi*19000*i/float(rate)))) for i in range(n)]\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(1)\n"
            "    wf.setsampwidth(2)\n"
            "    wf.setframerate(rate)\n"
            "    wf.writeframes(struct.pack('<%dh' % len(buf), *buf))\n"
            "sys.exit(0)\n",
        )
        res = acoustic_probe.run_capture_probe(
            rate=48000,
            channels=1,
            window_s=0.1,
            tinycap_bin=slow_cap,
            alsa_lock=self.lock_path,
        )
        self.assertEqual(res["status"], "OK")
        self.assertEqual(res["returncode"], 0)
        self.assertTrue(res["clean_sigint_exit"])
        self.assertGreater(res["non_zero_frames"], 0)

    def test_stop_signal_interrupts_startup_wait_immediately(self):
        silent_cap = _write_executable(
            os.path.join(self.tmpdir, "silent_cap.py"),
            "#!/usr/bin/env python3\n"
            "import time\n"
            "time.sleep(5)\n",
        )
        timer = threading.Timer(0.1, acoustic_probe._handle_stop_signal, args=(15, None))
        timer.start()
        t0 = time.monotonic()
        try:
            res = acoustic_probe.run_capture_probe(
                rate=48000,
                channels=1,
                window_s=1.5,
                tinycap_bin=silent_cap,
                alsa_lock=self.lock_path,
            )
        finally:
            timer.cancel()
        elapsed = time.monotonic() - t0
        self.assertEqual(res["status"], acoustic_probe.STANDBY_ALSA_BUSY)
        self.assertLess(elapsed, 0.8)


class TestAcousticSignalMathAndFixtures(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_fft_test_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_19khz_tone_48khz_and_96khz_high_snr(self):
        for rate in (48000, 96000):
            wav_path = os.path.join(self.tmpdir, f"tone_{rate}.wav")
            _make_synthetic_wav(
                wav_path,
                sample_rate=rate,
                duration_s=0.5,
                tones=[(19000.0, 0.35)],
                noise_amp=0.01,
            )
            pcm = acoustic_probe.read_wav_pcm16(wav_path)
            self.assertEqual(pcm["sample_rate"], rate)
            self.assertGreater(pcm["non_zero_frames"], 0)
            spec = acoustic_probe.analyze_spectrum(
                pcm["channel_samples"][0], sample_rate=rate, carrier_hz=19000.0
            )
            self.assertIsNotNone(spec)
            self.assertAlmostEqual(spec["carrier_peak_hz"], 19000.0, delta=10.0)
            self.assertGreater(spec["snr_db"], 25.0)

    def test_doppler_upper_and_lower_sideband_detection(self):
        # Upper sideband (+85 Hz approaching motion)
        upper_wav = os.path.join(self.tmpdir, "doppler_upper.wav")
        _make_synthetic_wav(
            upper_wav,
            sample_rate=48000,
            duration_s=0.5,
            tones=[(19000.0, 0.4), (19085.0, 0.12)],
            noise_amp=0.01,
        )
        pcm_u = acoustic_probe.read_wav_pcm16(upper_wav)
        spec_u = acoustic_probe.analyze_spectrum(
            pcm_u["channel_samples"][0], sample_rate=48000, carrier_hz=19000.0
        )
        self.assertAlmostEqual(
            spec_u["doppler"]["dominant_shift_hz"], 85.0, delta=10.0
        )
        self.assertGreater(spec_u["doppler"]["upper"]["peak_snr_db"], 15.0)
        self.assertGreater(spec_u["doppler"]["asymmetry_db"], 5.0)

        # Lower sideband (-90 Hz receding motion)
        lower_wav = os.path.join(self.tmpdir, "doppler_lower.wav")
        _make_synthetic_wav(
            lower_wav,
            sample_rate=48000,
            duration_s=0.5,
            tones=[(19000.0, 0.4), (18910.0, 0.12)],
            noise_amp=0.01,
        )
        pcm_l = acoustic_probe.read_wav_pcm16(lower_wav)
        spec_l = acoustic_probe.analyze_spectrum(
            pcm_l["channel_samples"][0], sample_rate=48000, carrier_hz=19000.0
        )
        self.assertAlmostEqual(
            spec_l["doppler"]["dominant_shift_hz"], -90.0, delta=10.0
        )
        self.assertGreater(spec_l["doppler"]["lower"]["peak_snr_db"], 15.0)
        self.assertLess(spec_l["doppler"]["asymmetry_db"], -5.0)

    def test_noise_only_fails_10db_gate(self):
        noise_wav = os.path.join(self.tmpdir, "noise.wav")
        _make_synthetic_wav(
            noise_wav, sample_rate=48000, duration_s=0.5, tones=(), noise_amp=0.1
        )
        pcm = acoustic_probe.read_wav_pcm16(noise_wav)
        spec = acoustic_probe.analyze_spectrum(
            pcm["channel_samples"][0], sample_rate=48000, carrier_hz=19000.0
        )
        self.assertLess(spec["snr_db"], 10.0)

    def test_stereo_wav_per_channel_rms(self):
        stereo_wav = os.path.join(self.tmpdir, "stereo.wav")
        _make_synthetic_wav(
            stereo_wav,
            sample_rate=48000,
            duration_s=0.25,
            channels=2,
            tones=[(19000.0, 0.4)],
            ch1_silent=True,
        )
        pcm = acoustic_probe.read_wav_pcm16(stereo_wav)
        self.assertEqual(pcm["channels"], 2)
        self.assertGreater(pcm["channel_rms"][0], 0.2)
        self.assertEqual(pcm["channel_rms"][1], 0.0)

    def test_generate_stimulus_wav_sine_and_fmcw(self):
        sine_wav = os.path.join(self.tmpdir, "stim_sine.wav")
        acoustic_probe.generate_stimulus_wav(
            sine_wav,
            sample_rate=48000,
            duration_s=0.3,
            waveform="sine",
            freq_start_hz=19500.0,
        )
        pcm_s = acoustic_probe.read_wav_pcm16(sine_wav)
        spec_s = acoustic_probe.analyze_spectrum(
            pcm_s["channel_samples"][0], sample_rate=48000, carrier_hz=19500.0
        )
        self.assertAlmostEqual(spec_s["carrier_peak_hz"], 19500.0, delta=10.0)

        fmcw_wav = os.path.join(self.tmpdir, "stim_fmcw.wav")
        acoustic_probe.generate_stimulus_wav(
            fmcw_wav,
            sample_rate=48000,
            duration_s=0.3,
            waveform="fmcw",
            freq_start_hz=19000.0,
            freq_end_hz=21000.0,
        )
        pcm_f = acoustic_probe.read_wav_pcm16(fmcw_wav)
        self.assertGreater(pcm_f["non_zero_frames"], 10000)
        self.assertGreater(pcm_f["channel_rms"][0], 0.2)

    def test_end_to_end_probe_suite_active_mode_and_gates(self):
        lock_path = os.path.join(self.tmpdir, "alsa.lock")
        out_path = os.path.join(self.tmpdir, "lab_acoustic.json")

        # Stub tinycap: succeeds at 48000 Hz (mono/stereo) with 19 kHz + +75 Hz Doppler,
        # fails at 96000 Hz to test mixed probe matrix.
        stub_cap = _write_executable(
            os.path.join(self.tmpdir, "stub_tinycap_matrix.py"),
            "#!/usr/bin/env python3\n"
            "import math, random, signal, struct, sys, time, wave\n"
            "args = sys.argv[1:]\n"
            "out = args[0]\n"
            "rate = int(args[args.index('-r') + 1])\n"
            "ch = int(args[args.index('-c') + 1])\n"
            "if rate == 96000:\n"
            "    sys.exit(1)\n"
            "running = True\n"
            "def on_int(s, f):\n"
            "    global running\n"
            "    running = False\n"
            "signal.signal(signal.SIGINT, on_int)\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(ch)\n"
            "    wf.setsampwidth(2)\n"
            "    wf.setframerate(rate)\n"
            "    wf.writeframes(b'')\n"
            "while running:\n"
            "    time.sleep(0.02)\n"
            "rng = random.Random(7)\n"
            "n = int(rate * 0.4)\n"
            "buf = []\n"
            "for i in range(n):\n"
            "    t = i / float(rate)\n"
            "    v = 0.35 * math.sin(2*math.pi*19000*t) + 0.1 * math.sin(2*math.pi*19075*t) + rng.uniform(-0.01, 0.01)\n"
            "    s = int(max(-32767, min(32767, round(v * 32767))))\n"
            "    for _ in range(ch):\n"
            "        buf.append(s)\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(ch)\n"
            "    wf.setsampwidth(2)\n"
            "    wf.setframerate(rate)\n"
            "    wf.writeframes(struct.pack('<%dh' % len(buf), *buf))\n"
            "sys.exit(0)\n",
        )
        stub_play = _write_executable(
            os.path.join(self.tmpdir, "stub_tinyplay.py"),
            "#!/usr/bin/env python3\nimport time\ntime.sleep(5)\n",
        )

        res = acoustic_probe.run_probe_suite(
            rates=(48000, 96000),
            channels=(1, 2),
            window_s=0.2,
            carrier_hz=19000.0,
            active_mode=True,
            stimulus_waveform="sine",
            tinycap_bin=stub_cap,
            tinyplay_bin=stub_play,
            alsa_lock=lock_path,
            out_path=out_path,
        )

        self.assertEqual(res["status"], "OK")
        self.assertEqual(res["mode"], "active")
        self.assertEqual(len(res["probes"]), 4)
        self.assertEqual(res["probes"][0]["status"], "OK")
        self.assertEqual(res["probes"][1]["status"], "OK")
        self.assertEqual(
            res["probes"][2]["status"], acoustic_probe.STANDBY_UNSUPPORTED_RATE
        )
        self.assertEqual(
            res["probes"][3]["status"], acoustic_probe.STANDBY_UNSUPPORTED_RATE
        )
        self.assertIsNotNone(res["active_probe"])
        self.assertEqual(res["active_probe"]["status"], "OK")
        self.assertEqual(res["active_probe"]["rate_hz"], 48000)

        gates = res["graduation_gates"]
        self.assertEqual(gates["gate_1_high_rate_capture"]["status"], "PASS")
        self.assertEqual(gates["gate_2_signal_and_doppler"]["status"], "PASS")
        self.assertEqual(gates["gate_3_ptt_soak"]["status"], "UNVERIFIED_ON_DEVICE")
        self.assertFalse(gates["ready_for_production_graduation"])

        # Verify atomic JSON file on disk matches returned payload
        with open(out_path, "r", encoding="utf-8") as fh:
            disk = json.load(fh)
        self.assertEqual(disk["status"], "OK")
        self.assertIn("unverified_hardware_assumptions", disk)
        self.assertEqual(
            disk["unverified_hardware_assumptions"]["codec_48khz_96khz_support"],
            "UNVERIFIED_ON_DEVICE",
        )


class TestAcousticProbeHardeningAndCli(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_probe_hardening_")
        self.lock_path = os.path.join(self.tmpdir, "alsa_pcm0c8.lock")
        acoustic_probe.reset_stop_flag()

    def tearDown(self):
        acoustic_probe.reset_stop_flag()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _make_stub_cap_valid(self, name="stub_cap_valid.py"):
        return _write_executable(
            os.path.join(self.tmpdir, name),
            "#!/usr/bin/env python3\n"
            "import math, signal, struct, sys, time, wave\n"
            "args = sys.argv[1:]\n"
            "out = args[0]\n"
            "rate = int(args[args.index('-r') + 1])\n"
            "ch = int(args[args.index('-c') + 1])\n"
            "running = True\n"
            "def on_int(s, f):\n"
            "    global running\n"
            "    running = False\n"
            "signal.signal(signal.SIGINT, on_int)\n"
            "while running:\n"
            "    time.sleep(0.01)\n"
            "n = 4096\n"
            "vals = [int(round(0.4 * 32767 * math.sin(2*math.pi*19000*i/rate))) for i in range(n)]\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(ch); wf.setsampwidth(2); wf.setframerate(rate)\n"
            "    wf.writeframes(struct.pack('<%dh' % len(vals), *vals))\n"
            "sys.exit(0)\n",
        )

    def test_active_mode_fails_when_tinyplay_exits_nonzero(self):
        stub_cap = self._make_stub_cap_valid()
        fail_play = _write_executable(
            os.path.join(self.tmpdir, "fail_play.py"),
            "#!/usr/bin/env python3\nimport sys\nsys.exit(1)\n",
        )
        res = acoustic_probe.run_capture_probe(
            rate=48000,
            channels=1,
            window_s=0.3,
            tinycap_bin=stub_cap,
            tinyplay_bin=fail_play,
            alsa_lock=self.lock_path,
            active_mode=True,
        )
        self.assertEqual(res["status"], acoustic_probe.STANDBY_UNSUPPORTED_RATE)
        self.assertEqual(res["play_returncode"], 1)
        self.assertIn("tinyplay exited with code 1", res.get("detail", ""))
        self.assertIsNone(res["spectrum"])

    def test_alsa_lock_free_during_wav_synthesis_and_dsp_in_capture_probe(self):
        from unittest import mock

        stub_cap = self._make_stub_cap_valid()
        stub_play = _write_executable(
            os.path.join(self.tmpdir, "stub_play_sleep.py"),
            "#!/usr/bin/env python3\nimport time\ntime.sleep(5)\n",
        )
        lock_states = {}

        def _is_lock_free():
            fh = acoustic_probe.acquire_alsa_lock_nb(self.lock_path)
            if fh is None:
                return False
            acoustic_probe.release_alsa_lock(fh)
            return True

        orig_gen = acoustic_probe.generate_stimulus_wav
        orig_read = acoustic_probe.read_wav_pcm16
        orig_spec = acoustic_probe.analyze_spectrum

        def wrapped_gen(*args, **kwargs):
            lock_states["generate_stimulus_wav"] = _is_lock_free()
            return orig_gen(*args, **kwargs)

        def wrapped_read(*args, **kwargs):
            lock_states["read_wav_pcm16"] = _is_lock_free()
            return orig_read(*args, **kwargs)

        def wrapped_spec(*args, **kwargs):
            lock_states["analyze_spectrum"] = _is_lock_free()
            return orig_spec(*args, **kwargs)

        with (
            mock.patch.object(acoustic_probe, "generate_stimulus_wav", side_effect=wrapped_gen),
            mock.patch.object(acoustic_probe, "read_wav_pcm16", side_effect=wrapped_read),
            mock.patch.object(acoustic_probe, "analyze_spectrum", side_effect=wrapped_spec),
        ):
            res = acoustic_probe.run_capture_probe(
                rate=48000,
                channels=1,
                window_s=0.1,
                tinycap_bin=stub_cap,
                tinyplay_bin=stub_play,
                alsa_lock=self.lock_path,
                active_mode=True,
            )

        self.assertEqual(res["status"], "OK")
        self.assertTrue(lock_states.get("generate_stimulus_wav"))
        self.assertTrue(lock_states.get("read_wav_pcm16"))
        self.assertTrue(lock_states.get("analyze_spectrum"))

    def test_cli_forwards_card_capture_dev_and_play_dev(self):
        from unittest import mock

        args = acoustic_probe.parse_args(
            ["--card", "2", "--capture-dev", "5", "--play-dev", "3", "--active"]
        )
        self.assertEqual(args.card, 2)
        self.assertEqual(args.capture_dev, 5)
        self.assertEqual(args.play_dev, 3)

        captured = {}

        def fake_suite(**kwargs):
            captured.update(kwargs)
            return {"status": "OK"}

        with (
            mock.patch.object(acoustic_probe, "run_probe_suite", side_effect=fake_suite),
            mock.patch.object(acoustic_probe, "install_signal_handlers"),
        ):
            rc = acoustic_probe.main(
                ["--card", "2", "--capture-dev", "5", "--play-dev", "3", "--active"]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(captured["card"], 2)
        self.assertEqual(captured["capture_dev"], 5)
        self.assertEqual(captured["play_dev"], 3)

    def _write_fmcw_stub_cap(
        self,
        filename,
        preroll_s=0.0,
        active_s=0.6,
        trail_s=0.0,
        offset_samples=321,
        sigma=0.0,
        moving=False,
        seed=42,
    ):
        return _write_executable(
            os.path.join(self.tmpdir, filename),
            "#!/usr/bin/env python3\n"
            "import math, random, signal, struct, sys, time, wave\n"
            "args = sys.argv[1:]\n"
            "out = args[0]\n"
            "rate = int(args[args.index('-r') + 1])\n"
            "ch = int(args[args.index('-c') + 1])\n"
            "running = True\n"
            "def on_int(s, f):\n"
            "    global running\n"
            "    running = False\n"
            "signal.signal(signal.SIGINT, on_int)\n"
            "with open(out + '.ready', 'w') as fh:\n"
            "    fh.write('ready')\n"
            "while running:\n"
            "    time.sleep(0.01)\n"
            f"preroll_s = {float(preroll_s)!r}\n"
            f"active_s = {float(active_s)!r}\n"
            f"trail_s = {float(trail_s)!r}\n"
            f"offset_samples = {int(offset_samples)!r}\n"
            f"sigma = {float(sigma)!r}\n"
            f"moving = {bool(moving)!r}\n"
            f"rng = random.Random({int(seed)!r})\n"
            "L = int(round(rate * 0.1))\n"
            "t_sweep = L / float(rate)\n"
            "k = 2000.0 / t_sweep\n"
            "n_pre = int(round(rate * preroll_s))\n"
            "n_act = int(round(rate * active_s))\n"
            "n_tr = int(round(rate * trail_s))\n"
            "vals = []\n"
            "for i in range(n_pre + n_act + n_tr):\n"
            "    v = 0.0\n"
            "    if n_pre <= i < n_pre + n_act:\n"
            "        j = i - n_pre\n"
            "        t = ((j - offset_samples) % L) / float(rate)\n"
            "        v = 0.4 * math.sin(2.0 * math.pi * (19000.0 * t + 0.5 * k * t * t))\n"
            "        if moving:\n"
            "            t_abs = j / float(rate)\n"
            "            tau = 2.0 * (0.6 + 0.4 * t_abs) / 343.0\n"
            "            t_d = ((j - offset_samples) / float(rate) - tau) % t_sweep\n"
            "            v += 0.12 * math.sin(2.0 * math.pi * (19000.0 * t_d + 0.5 * k * t_d * t_d))\n"
            "    if sigma > 0.0:\n"
            "        v += rng.gauss(0.0, sigma)\n"
            "    s = int(max(-32767, min(32767, round(v * 32767.0))))\n"
            "    for _ in range(ch):\n"
            "        vals.append(s)\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(ch); wf.setsampwidth(2); wf.setframerate(rate)\n"
            "    wf.writeframes(struct.pack('<%dh' % len(vals), *vals))\n"
            "sys.exit(0)\n",
        )

    def test_run_capture_probe_routes_fmcw_to_analyze_fmcw_with_lock_free(self):
        from unittest import mock

        fmcw_cap = self._write_fmcw_stub_cap(
            "stub_cap_fmcw.py",
            preroll_s=0.0,
            active_s=0.6,
            trail_s=0.0,
            offset_samples=321,
        )
        stub_play = _write_executable(
            os.path.join(self.tmpdir, "stub_play_fmcw.py"),
            "#!/usr/bin/env python3\nimport time\ntime.sleep(5)\n",
        )
        lock_states = {}

        def _is_lock_free():
            fh = acoustic_probe.acquire_alsa_lock_nb(self.lock_path)
            if fh is None:
                return False
            acoustic_probe.release_alsa_lock(fh)
            return True

        orig_gen = acoustic_probe.generate_stimulus_wav
        orig_read = acoustic_probe.read_wav_pcm16
        orig_fmcw = acoustic_probe.analyze_fmcw

        def wrapped_gen(*args, **kwargs):
            lock_states["generate_stimulus_wav"] = _is_lock_free()
            return orig_gen(*args, **kwargs)

        def wrapped_read(*args, **kwargs):
            lock_states["read_wav_pcm16"] = _is_lock_free()
            return orig_read(*args, **kwargs)

        def wrapped_fmcw(*args, **kwargs):
            lock_states["analyze_fmcw"] = _is_lock_free()
            return orig_fmcw(*args, **kwargs)

        with (
            mock.patch.object(acoustic_probe, "generate_stimulus_wav", side_effect=wrapped_gen),
            mock.patch.object(acoustic_probe, "read_wav_pcm16", side_effect=wrapped_read),
            mock.patch.object(acoustic_probe, "analyze_fmcw", side_effect=wrapped_fmcw),
            mock.patch.object(acoustic_probe, "analyze_spectrum") as mock_cw,
        ):
            res = acoustic_probe.run_capture_probe(
                rate=48000,
                channels=1,
                window_s=0.1,
                tinycap_bin=fmcw_cap,
                tinyplay_bin=stub_play,
                alsa_lock=self.lock_path,
                active_mode=True,
                stimulus_waveform="fmcw",
            )

        self.assertEqual(res["status"], "OK")
        self.assertEqual(res["stimulus_waveform"], "fmcw")
        self.assertEqual(res["spectrum"]["analysis_mode"], acoustic_probe.ANALYSIS_MODE_FMCW_DECHIRP)
        self.assertGreaterEqual(res["spectrum"]["beat_snr_db"], 10.0)
        self.assertLess(res["spectrum"]["motion_contrast_db"], 10.0)
        mock_cw.assert_not_called()
        self.assertTrue(lock_states.get("generate_stimulus_wav"))
        self.assertTrue(lock_states.get("read_wav_pcm16"))
        self.assertTrue(lock_states.get("analyze_fmcw"))

    def test_run_capture_probe_fmcw_with_preroll_and_trailing_silence(self):
        stub_play = _write_executable(
            os.path.join(self.tmpdir, "stub_play_fmcw_preroll.py"),
            "#!/usr/bin/env python3\nimport time\ntime.sleep(5)\n",
        )
        for moving, expected_gate2 in ((False, "FAIL"), (True, "PASS")):
            cap = self._write_fmcw_stub_cap(
                f"stub_cap_fmcw_preroll_{'mov' if moving else 'stat'}.py",
                preroll_s=0.4,
                active_s=0.8,
                trail_s=0.1,
                offset_samples=0,
                sigma=0.05,
                moving=moving,
            )
            res = acoustic_probe.run_capture_probe(
                rate=48000,
                channels=1,
                window_s=0.1,
                tinycap_bin=cap,
                tinyplay_bin=stub_play,
                alsa_lock=self.lock_path,
                active_mode=True,
                stimulus_waveform="fmcw",
            )
            self.assertEqual(res["status"], "OK")
            spec = res["spectrum"]
            self.assertIsNotNone(spec)
            self.assertGreaterEqual(spec["sync_offset_samples"], int(round(48000 * 0.4)))
            self.assertGreaterEqual(spec["sweeps_analyzed"], 6)
            self.assertGreaterEqual(spec["beat_snr_db"], 10.0)
            gates = acoustic_probe.evaluate_graduation_gates([], active_probe=res)
            self.assertEqual(
                gates["gate_2_signal_and_doppler"]["status"], expected_gate2
            )


class TestBlackmanHarrisAndFmcwDechirp(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_fmcw_test_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    @staticmethod
    def _quantize_samples(float_samples):
        out = []
        for v in float_samples:
            s = int(max(-32767, min(32767, round(v * 32767.0))))
            out.append(s / 32768.0)
        return out

    def _make_fmcw_samples(
        self,
        sample_rate=48000,
        duration_s=1.0,
        f0=19000.0,
        f1=21000.0,
        sweep_s=0.1,
        offset_samples=1234,
        sigma=0.0,
        moving=False,
        seed=42,
        preroll_s=0.0,
        trail_s=0.0,
    ):
        sweep_frames = int(round(sample_rate * sweep_s))
        n_pre = int(round(sample_rate * preroll_s))
        n_act = int(round(sample_rate * duration_s))
        n_tr = int(round(sample_rate * trail_s))
        t_sweep = sweep_frames / float(sample_rate)
        k = (f1 - f0) / t_sweep
        rng = random.Random(seed)
        raw = []
        for i in range(n_pre + n_act + n_tr):
            v = 0.0
            if n_pre <= i < n_pre + n_act:
                j = i - n_pre
                t = ((j - offset_samples) % sweep_frames) / float(sample_rate)
                v = 0.4 * math.sin(2.0 * math.pi * (f0 * t + 0.5 * k * t * t))
                if moving:
                    t_abs = j / float(sample_rate)
                    tau = 2.0 * (0.6 + 0.4 * t_abs) / acoustic_probe.SPEED_OF_SOUND_M_S
                    t_d = ((j - offset_samples) / float(sample_rate) - tau) % t_sweep
                    v += 0.12 * math.sin(2.0 * math.pi * (f0 * t_d + 0.5 * k * t_d * t_d))
            if sigma > 0.0:
                v += rng.gauss(0.0, sigma)
            raw.append(v)
        return self._quantize_samples(raw)

    def test_stationary_cw_noiseless_and_awgn_reject_false_doppler_48k_and_96k(self):
        for rate, expected_fft in ((48000, 16384), (96000, 32768)):
            n = int(round(rate * 0.6))
            for sigma in (0.0, 0.01):
                rng = random.Random(101 + rate)
                raw = []
                for i in range(n):
                    v = 0.4 * math.sin(2.0 * math.pi * 19000.0 * i / float(rate))
                    if sigma > 0.0:
                        v += rng.gauss(0.0, sigma)
                    raw.append(v)
                samples = self._quantize_samples(raw)
                spec = acoustic_probe.analyze_spectrum(
                    samples, sample_rate=rate, carrier_hz=19000.0
                )
                self.assertIsNotNone(spec)
                self.assertEqual(spec["analysis_mode"], acoustic_probe.ANALYSIS_MODE_CW_DOPPLER)
                self.assertEqual(spec["fft_size"], expected_fft)
                self.assertGreater(spec["snr_db"], 25.0)
                self.assertLess(spec["doppler"]["dominant_snr_db"], 10.0)
                self.assertLess(spec["doppler"]["lower"]["peak_snr_db"], 10.0)
                self.assertLess(spec["doppler"]["upper"]["peak_snr_db"], 10.0)
                if sigma == 0.0:
                    # Blackman-Harris sidelobes at >= 20 Hz must drop > 90 dB below carrier
                    max_sb_pow = max(
                        spec["doppler"]["lower"]["peak_power"],
                        spec["doppler"]["upper"]["peak_power"],
                    )
                    rel_db = 10.0 * math.log10(
                        max(max_sb_pow, 1e-20) / spec["carrier_peak_power"]
                    )
                    self.assertLess(rel_db, -90.0)

                probe = {
                    "status": "OK",
                    "rate_hz": rate,
                    "clean_sigint_exit": True,
                    "non_zero_frames": n,
                    "spectrum": spec,
                }
                gates = acoustic_probe.evaluate_graduation_gates([probe])
                self.assertEqual(gates["gate_2_signal_and_doppler"]["status"], "FAIL")

    def test_bin_aligned_stimulus_generation_snaps_to_fft_bin(self):
        wav_path = os.path.join(self.tmpdir, "aligned_sine.wav")
        acoustic_probe.generate_stimulus_wav(
            wav_path,
            sample_rate=48000,
            duration_s=0.6,
            waveform="sine",
            freq_start_hz=19000.0,
            align_to_fft_bin=True,
        )
        expected_hz = acoustic_probe.align_carrier_to_fft_bin(19000.0, 48000)
        pcm = acoustic_probe.read_wav_pcm16(wav_path)
        spec = acoustic_probe.analyze_spectrum(
            pcm["channel_samples"][0], sample_rate=48000, carrier_hz=19000.0
        )
        self.assertAlmostEqual(spec["carrier_peak_hz"], expected_hz, delta=0.05)
        self.assertLess(spec["doppler"]["dominant_snr_db"], 10.0)

    def test_fmcw_zero_motion_noiseless_and_awgn_fail_gate2(self):
        for sigma in (0.0, 0.15):
            samples = self._make_fmcw_samples(
                sample_rate=48000,
                duration_s=1.0,
                offset_samples=1234,
                sigma=sigma,
                moving=False,
            )
            spec = acoustic_probe.analyze_fmcw(
                samples,
                sample_rate=48000,
                freq_start_hz=19000.0,
                freq_end_hz=21000.0,
                sweep_s=0.1,
            )
            self.assertIsNotNone(spec)
            self.assertEqual(spec["analysis_mode"], acoustic_probe.ANALYSIS_MODE_FMCW_DECHIRP)
            self.assertEqual(spec["sync_offset_samples"], 1234)
            self.assertGreaterEqual(spec["sweeps_analyzed"], 8)
            self.assertGreaterEqual(spec["beat_snr_db"], 10.0)
            self.assertLess(spec["motion_contrast_db"], 10.0)

            probe = {
                "status": "OK",
                "rate_hz": 48000,
                "clean_sigint_exit": True,
                "non_zero_frames": len(samples),
                "spectrum": spec,
            }
            gates = acoustic_probe.evaluate_graduation_gates([], active_probe=probe)
            self.assertEqual(gates["gate_2_signal_and_doppler"]["status"], "FAIL")

    def test_fmcw_moving_target_detects_motion_contrast_and_passes_gate2(self):
        for sigma in (0.0, 0.15):
            samples = self._make_fmcw_samples(
                sample_rate=48000,
                duration_s=1.0,
                offset_samples=987,
                sigma=sigma,
                moving=True,
            )
            spec = acoustic_probe.analyze_fmcw(
                samples,
                sample_rate=48000,
                freq_start_hz=19000.0,
                freq_end_hz=21000.0,
                sweep_s=0.1,
            )
            self.assertIsNotNone(spec)
            self.assertEqual(spec["analysis_mode"], acoustic_probe.ANALYSIS_MODE_FMCW_DECHIRP)
            self.assertEqual(spec["sync_offset_samples"], 987)
            self.assertGreaterEqual(spec["beat_snr_db"], 10.0)
            self.assertGreaterEqual(spec["motion_contrast_db"], 10.0)
            self.assertGreater(spec["motion_peak_hz"], 50.0)
            self.assertLess(spec["motion_peak_hz"], 250.0)

            probe = {
                "status": "OK",
                "rate_hz": 48000,
                "clean_sigint_exit": True,
                "non_zero_frames": len(samples),
                "spectrum": spec,
            }
            gates = acoustic_probe.evaluate_graduation_gates([], active_probe=probe)
            self.assertEqual(gates["gate_2_signal_and_doppler"]["status"], "PASS")

    def test_evaluate_graduation_gates_rejects_low_carrier_cw_even_with_sideband_spike(self):
        low_carrier_probe = {
            "status": "OK",
            "rate_hz": 48000,
            "clean_sigint_exit": True,
            "non_zero_frames": 48000,
            "spectrum": {
                "analysis_mode": acoustic_probe.ANALYSIS_MODE_CW_DOPPLER,
                "snr_db": 4.5,
                "doppler": {"dominant_snr_db": 28.0},
            },
        }
        gates = acoustic_probe.evaluate_graduation_gates([low_carrier_probe])
        self.assertEqual(gates["gate_2_signal_and_doppler"]["status"], "FAIL")

        single_sweep_fmcw = {
            "status": "OK",
            "rate_hz": 48000,
            "clean_sigint_exit": True,
            "non_zero_frames": 4800,
            "spectrum": {
                "analysis_mode": acoustic_probe.ANALYSIS_MODE_FMCW_DECHIRP,
                "sweeps_analyzed": 1,
                "beat_snr_db": 40.0,
                "motion_contrast_db": 25.0,
            },
        }
        gates_fmcw = acoustic_probe.evaluate_graduation_gates([], active_probe=single_sweep_fmcw)
        self.assertEqual(gates_fmcw["gate_2_signal_and_doppler"]["status"], "FAIL")

    def test_fmcw_preroll_stationary_fails_and_moving_passes_gate2(self):
        rate = 48000
        for preroll_s in (0.1, 0.4, 0.65, 1.25):
            expected_start = int(round(rate * preroll_s))
            for sigma in (0.0, 0.05):
                # Stationary capture with silent/AWGN pre-roll and trailing silence must fail Gate 2
                stat_samples = self._make_fmcw_samples(
                    sample_rate=rate,
                    duration_s=0.8,
                    offset_samples=0,
                    sigma=sigma,
                    moving=False,
                    preroll_s=preroll_s,
                    trail_s=0.1,
                )
                stat_spec = acoustic_probe.analyze_fmcw(
                    stat_samples,
                    sample_rate=rate,
                    freq_start_hz=19000.0,
                    freq_end_hz=21000.0,
                    sweep_s=0.1,
                )
                self.assertIsNotNone(stat_spec)
                self.assertEqual(stat_spec["sync_offset_samples"], expected_start)
                self.assertAlmostEqual(stat_spec["sync_offset_s"], preroll_s, places=5)
                self.assertGreaterEqual(stat_spec["sweeps_analyzed"], 6)
                self.assertGreaterEqual(stat_spec["beat_snr_db"], 10.0)
                self.assertLess(stat_spec["motion_contrast_db"], 10.0)
                stat_probe = {
                    "status": "OK",
                    "rate_hz": rate,
                    "clean_sigint_exit": True,
                    "non_zero_frames": len(stat_samples),
                    "spectrum": stat_spec,
                }
                stat_gates = acoustic_probe.evaluate_graduation_gates(
                    [], active_probe=stat_probe
                )
                self.assertEqual(
                    stat_gates["gate_2_signal_and_doppler"]["status"], "FAIL"
                )

                # Moving capture with identical pre-roll and trailing silence must pass Gate 2
                mov_samples = self._make_fmcw_samples(
                    sample_rate=rate,
                    duration_s=0.8,
                    offset_samples=0,
                    sigma=sigma,
                    moving=True,
                    preroll_s=preroll_s,
                    trail_s=0.1,
                )
                mov_spec = acoustic_probe.analyze_fmcw(
                    mov_samples,
                    sample_rate=rate,
                    freq_start_hz=19000.0,
                    freq_end_hz=21000.0,
                    sweep_s=0.1,
                )
                self.assertIsNotNone(mov_spec)
                self.assertEqual(mov_spec["sync_offset_samples"], expected_start)
                self.assertGreaterEqual(mov_spec["sweeps_analyzed"], 6)
                self.assertGreaterEqual(mov_spec["beat_snr_db"], 10.0)
                self.assertGreaterEqual(mov_spec["motion_contrast_db"], 10.0)
                mov_probe = {
                    "status": "OK",
                    "rate_hz": rate,
                    "clean_sigint_exit": True,
                    "non_zero_frames": len(mov_samples),
                    "spectrum": mov_spec,
                }
                mov_gates = acoustic_probe.evaluate_graduation_gates(
                    [], active_probe=mov_probe
                )
                self.assertEqual(
                    mov_gates["gate_2_signal_and_doppler"]["status"], "PASS"
                )

    def test_fmcw_partial_boundary_sweeps_excluded_from_stationary_analysis(self):
        rate = 48000
        # Mid-sweep start and mid-sweep stop (partial leading and trailing boundary sweeps)
        for offset_in_active, active_s in ((1234, 0.85), (960, 0.82)):
            samples = self._make_fmcw_samples(
                sample_rate=rate,
                duration_s=active_s,
                offset_samples=offset_in_active,
                sigma=0.0,
                moving=False,
                preroll_s=0.1,
                trail_s=0.15,
            )
            spec = acoustic_probe.analyze_fmcw(
                samples,
                sample_rate=rate,
                freq_start_hz=19000.0,
                freq_end_hz=21000.0,
                sweep_s=0.1,
            )
            self.assertIsNotNone(spec)
            self.assertGreaterEqual(spec["sweeps_analyzed"], 6)
            self.assertGreaterEqual(spec["beat_snr_db"], 10.0)
            self.assertLess(spec["motion_contrast_db"], 10.0)
            probe = {
                "status": "OK",
                "rate_hz": rate,
                "clean_sigint_exit": True,
                "non_zero_frames": len(samples),
                "spectrum": spec,
            }
            gates = acoustic_probe.evaluate_graduation_gates([], active_probe=probe)
            self.assertEqual(gates["gate_2_signal_and_doppler"]["status"], "FAIL")

    def test_fmcw_fewer_than_two_active_sweeps_keeps_motion_contrast_none(self):
        rate = 48000
        samples = self._make_fmcw_samples(
            sample_rate=rate,
            duration_s=0.15,
            offset_samples=0,
            sigma=0.0,
            moving=False,
            preroll_s=1.25,
            trail_s=0.1,
        )
        spec = acoustic_probe.analyze_fmcw(
            samples,
            sample_rate=rate,
            freq_start_hz=19000.0,
            freq_end_hz=21000.0,
            sweep_s=0.1,
        )
        self.assertIsNotNone(spec)
        self.assertEqual(spec["sweeps_analyzed"], 1)
        self.assertIsNone(spec["motion_contrast_db"])
        self.assertGreaterEqual(spec["beat_snr_db"], 10.0)
        probe = {
            "status": "OK",
            "rate_hz": rate,
            "clean_sigint_exit": True,
            "non_zero_frames": len(samples),
            "spectrum": spec,
        }
        gates = acoustic_probe.evaluate_graduation_gates([], active_probe=probe)
        self.assertEqual(gates["gate_2_signal_and_doppler"]["status"], "FAIL")

    def test_fmcw_silent_and_awgn_only_fall_back_with_low_snr(self):
        rate = 48000
        n = int(round(rate * 1.0))
        rng = random.Random(99)
        cases = (
            [0.0] * n,
            self._quantize_samples([rng.gauss(0.0, 0.05) for _ in range(n)]),
        )
        for samples in cases:
            spec = acoustic_probe.analyze_fmcw(
                samples,
                sample_rate=rate,
                freq_start_hz=19000.0,
                freq_end_hz=21000.0,
                sweep_s=0.1,
            )
            self.assertIsNotNone(spec)
            self.assertLess(spec["beat_snr_db"], 10.0)
            probe = {
                "status": "OK",
                "rate_hz": rate,
                "clean_sigint_exit": True,
                "non_zero_frames": n,
                "spectrum": spec,
            }
            gates = acoustic_probe.evaluate_graduation_gates([], active_probe=probe)
            self.assertEqual(gates["gate_2_signal_and_doppler"]["status"], "FAIL")

    def test_find_chirp_sync_offset_fallback_scans_highest_energy_period(self):
        rate = 48000
        sweep_frames = 4800
        t_sweep = sweep_frames / float(rate)
        k_slope = 2000.0 / t_sweep
        ref_exp = []
        for i in range(sweep_frames):
            t = i / float(rate)
            phase = 2.0 * math.pi * (19000.0 * t + 0.5 * k_slope * t * t)
            ref_exp.append(complex(math.cos(phase), math.sin(phase)))

        # Period 0..3 are silent; periods 4 and 5 contain opposite-polarity chirps
        # so coherent folding cancels out (peak_ratio < 6.0), forcing the fallback
        # to scan all periods and correlate a high-energy active period instead of period 0.
        expected_lag = 777
        chirp_pos = [
            0.4
            * math.sin(
                2.0
                * math.pi
                * (
                    19000.0 * (((i - expected_lag) % sweep_frames) / float(rate))
                    + 0.5
                    * k_slope
                    * ((((i - expected_lag) % sweep_frames) / float(rate)) ** 2)
                )
            )
            for i in range(sweep_frames)
        ]
        chirp_neg = [-v for v in chirp_pos]
        samples = [0.0] * (4 * sweep_frames) + chirp_pos + chirp_neg + [0.0] * sweep_frames

        lag, ratio = acoustic_probe._find_chirp_sync_offset(
            samples, sweep_frames, ref_exp
        )
        self.assertEqual(lag, expected_lag)
        self.assertGreaterEqual(ratio, 6.0)

    def _scale_fmcw_sweeps(self, samples, sweep_frames, gain_by_sweep):
        scaled = list(samples)
        for sweep_idx, gain in gain_by_sweep.items():
            st = sweep_idx * sweep_frames
            en = min(len(scaled), st + sweep_frames)
            for i in range(st, en):
                scaled[i] = max(-1.0, min(1.0, scaled[i] * gain))
        return self._quantize_samples(scaled)

    def test_fmcw_moving_alternating_attenuation_retains_all_sweeps_and_passes_gate2(self):
        rate = 48000
        sweep_frames = 4800
        base_samples = self._make_fmcw_samples(
            sample_rate=rate,
            duration_s=1.0,
            offset_samples=0,
            sigma=0.0,
            moving=True,
        )
        baseline_spec = acoustic_probe.analyze_fmcw(
            base_samples,
            sample_rate=rate,
            freq_start_hz=19000.0,
            freq_end_hz=21000.0,
            sweep_s=0.1,
        )
        self.assertIsNotNone(baseline_spec)

        for atten_db in (0.0, 2.0, 3.0, 3.5, 5.0):
            gain = 10.0 ** (-atten_db / 20.0)
            gain_map = {m: gain for m in range(1, 10, 2)}
            samples = self._scale_fmcw_sweeps(base_samples, sweep_frames, gain_map)
            spec = acoustic_probe.analyze_fmcw(
                samples,
                sample_rate=rate,
                freq_start_hz=19000.0,
                freq_end_hz=21000.0,
                sweep_s=0.1,
            )
            self.assertIsNotNone(spec)
            self.assertEqual(spec["sweeps_analyzed"], 10)
            self.assertGreaterEqual(spec["beat_snr_db"], 10.0)
            self.assertIsNotNone(spec["motion_contrast_db"])
            self.assertGreaterEqual(spec["motion_contrast_db"], 10.0)
            if atten_db > 0.0:
                # raw_psd / beat_peak_power must remain unnormalized
                self.assertLess(
                    spec["beat_peak_power"], baseline_spec["beat_peak_power"]
                )
            probe = {
                "status": "OK",
                "rate_hz": rate,
                "clean_sigint_exit": True,
                "non_zero_frames": len(samples),
                "spectrum": spec,
            }
            gates = acoustic_probe.evaluate_graduation_gates([], active_probe=probe)
            self.assertEqual(gates["gate_2_signal_and_doppler"]["status"], "PASS")

    def test_fmcw_moving_single_sweep_spike_retains_all_sweeps_and_passes_gate2(self):
        rate = 48000
        sweep_frames = 4800
        base_samples = self._make_fmcw_samples(
            sample_rate=rate,
            duration_s=1.0,
            offset_samples=0,
            sigma=0.0,
            moving=True,
        )
        spike_gain = 10.0 ** (3.5 / 20.0)
        samples = self._scale_fmcw_sweeps(base_samples, sweep_frames, {4: spike_gain})
        spec = acoustic_probe.analyze_fmcw(
            samples,
            sample_rate=rate,
            freq_start_hz=19000.0,
            freq_end_hz=21000.0,
            sweep_s=0.1,
        )
        self.assertIsNotNone(spec)
        self.assertEqual(spec["sweeps_analyzed"], 10)
        self.assertGreaterEqual(spec["beat_snr_db"], 10.0)
        self.assertIsNotNone(spec["motion_contrast_db"])
        self.assertGreaterEqual(spec["motion_contrast_db"], 10.0)
        probe = {
            "status": "OK",
            "rate_hz": rate,
            "clean_sigint_exit": True,
            "non_zero_frames": len(samples),
            "spectrum": spec,
        }
        gates = acoustic_probe.evaluate_graduation_gates([], active_probe=probe)
        self.assertEqual(gates["gate_2_signal_and_doppler"]["status"], "PASS")

    def test_fmcw_moving_agc_step_down_retains_all_sweeps_and_passes_gate2(self):
        rate = 48000
        sweep_frames = 4800
        for sigma in (0.0, 0.05):
            base_samples = self._make_fmcw_samples(
                sample_rate=rate,
                duration_s=1.0,
                offset_samples=0,
                sigma=sigma,
                moving=True,
            )
            agc_gain = 10.0 ** (-4.0 / 20.0)
            gain_map = {m: agc_gain for m in range(1, 10)}
            samples = self._scale_fmcw_sweeps(base_samples, sweep_frames, gain_map)
            spec = acoustic_probe.analyze_fmcw(
                samples,
                sample_rate=rate,
                freq_start_hz=19000.0,
                freq_end_hz=21000.0,
                sweep_s=0.1,
            )
            self.assertIsNotNone(spec)
            self.assertEqual(spec["sweeps_analyzed"], 10)
            self.assertGreaterEqual(spec["beat_snr_db"], 10.0)
            self.assertIsNotNone(spec["motion_contrast_db"])
            self.assertGreaterEqual(spec["motion_contrast_db"], 10.0)
            probe = {
                "status": "OK",
                "rate_hz": rate,
                "clean_sigint_exit": True,
                "non_zero_frames": len(samples),
                "spectrum": spec,
            }
            gates = acoustic_probe.evaluate_graduation_gates([], active_probe=probe)
            self.assertEqual(gates["gate_2_signal_and_doppler"]["status"], "PASS")

    def test_fmcw_stationary_agc_step_down_rejects_false_motion_and_fails_gate2(self):
        rate = 48000
        sweep_frames = 4800
        t_sweep = sweep_frames / float(rate)
        f0 = 19000.0
        k = 2000.0 / t_sweep
        tau_wall = 2.0 * 1.0 / acoustic_probe.SPEED_OF_SOUND_M_S
        agc_gain = 10.0 ** (-4.0 / 20.0)

        for sigma in (0.0, 0.05):
            # Include both direct path and a stationary wall reflection in the beat band
            rng = random.Random(321 + int(sigma * 1000))
            raw = []
            for i in range(10 * sweep_frames):
                t = (i % sweep_frames) / float(rate)
                t_d = (i / float(rate) - tau_wall) % t_sweep
                v = 0.4 * math.sin(2.0 * math.pi * (f0 * t + 0.5 * k * t * t))
                v += 0.12 * math.sin(2.0 * math.pi * (f0 * t_d + 0.5 * k * t_d * t_d))
                if sigma > 0.0:
                    v += rng.gauss(0.0, sigma)
                if i >= sweep_frames:
                    v *= agc_gain
                raw.append(v)
            samples = self._quantize_samples(raw)
            spec = acoustic_probe.analyze_fmcw(
                samples,
                sample_rate=rate,
                freq_start_hz=19000.0,
                freq_end_hz=21000.0,
                sweep_s=0.1,
            )
            self.assertIsNotNone(spec)
            self.assertEqual(spec["sweeps_analyzed"], 10)
            self.assertGreaterEqual(spec["beat_snr_db"], 10.0)
            self.assertIsNotNone(spec["motion_contrast_db"])
            self.assertLess(spec["motion_contrast_db"], 10.0)
            probe = {
                "status": "OK",
                "rate_hz": rate,
                "clean_sigint_exit": True,
                "non_zero_frames": len(samples),
                "spectrum": spec,
            }
            gates = acoustic_probe.evaluate_graduation_gates([], active_probe=probe)
            self.assertEqual(gates["gate_2_signal_and_doppler"]["status"], "FAIL")

    def _make_rolloff_fmcw_samples(
        self,
        sample_rate=48000,
        duration_s=1.0,
        f0=19000.0,
        f1=21000.0,
        sweep_s=0.1,
        rolloff_db=12.0,
        knee_hz=None,
        knee_slope_db_per_khz=60.0,
        offset_samples=0,
        sigma=0.0,
        moving=False,
        preroll_s=0.0,
        trail_s=0.0,
        seed=77,
    ):
        sweep_frames = int(round(sample_rate * sweep_s))
        n_pre = int(round(sample_rate * preroll_s))
        n_act = int(round(sample_rate * duration_s))
        n_tr = int(round(sample_rate * trail_s))
        t_sweep = sweep_frames / float(sample_rate)
        k = (f1 - f0) / t_sweep
        rng = random.Random(seed)

        def _atten_for_frac(frac):
            if knee_hz is not None:
                f_inst = f0 + (f1 - f0) * frac
                atten_db = max(0.0, (f_inst - knee_hz) / 1000.0) * knee_slope_db_per_khz
            else:
                atten_db = rolloff_db * frac
            return 10.0 ** (-atten_db / 20.0)

        raw = []
        for i in range(n_pre + n_act + n_tr):
            v = 0.0
            if n_pre <= i < n_pre + n_act:
                j = i - n_pre
                pos = (j - offset_samples) % sweep_frames
                t = pos / float(sample_rate)
                # Ultrasonic transducer or codec anti-aliasing roll-off across f0..f1
                frac = pos / float(sweep_frames)
                atten = _atten_for_frac(frac)
                v = atten * 0.4 * math.sin(2.0 * math.pi * (f0 * t + 0.5 * k * t * t))
                if moving:
                    t_abs = j / float(sample_rate)
                    tau = 2.0 * (0.6 + 0.4 * t_abs) / acoustic_probe.SPEED_OF_SOUND_M_S
                    t_d = ((j - offset_samples) / float(sample_rate) - tau) % t_sweep
                    frac_d = t_d / t_sweep
                    atten_d = _atten_for_frac(frac_d)
                    v += (
                        atten_d
                        * 0.12
                        * math.sin(2.0 * math.pi * (f0 * t_d + 0.5 * k * t_d * t_d))
                    )
            if sigma > 0.0:
                v += rng.gauss(0.0, sigma)
            raw.append(v)
        return self._quantize_samples(raw)

    def test_fmcw_ultrasonic_rolloff_retains_sweeps_and_preserves_gate2(self):
        rate = 48000
        scenarios = []
        for f0, f1 in ((19000.0, 21000.0), (18000.0, 21000.0)):
            for rolloff_db in (6.0, 12.0, 15.0, 30.0, 35.0):
                scenarios.append((f0, f1, rolloff_db, None, 0.01))
        for knee_hz in (20500.0, 20250.0):
            scenarios.append((19000.0, 21000.0, 0.0, knee_hz, 0.005))

        for f0, f1, rolloff_db, knee_hz, sigma in scenarios:
            for moving in (True, False):
                samples = self._make_rolloff_fmcw_samples(
                    sample_rate=rate,
                    duration_s=1.0,
                    f0=f0,
                    f1=f1,
                    sweep_s=0.1,
                    rolloff_db=rolloff_db,
                    knee_hz=knee_hz,
                    knee_slope_db_per_khz=60.0,
                    sigma=sigma,
                    moving=moving,
                )
                spec = acoustic_probe.analyze_fmcw(
                    samples,
                    sample_rate=rate,
                    freq_start_hz=f0,
                    freq_end_hz=f1,
                    sweep_s=0.1,
                )
                self.assertIsNotNone(spec)
                self.assertEqual(spec["sweeps_analyzed"], 10)
                self.assertGreaterEqual(spec["beat_snr_db"], 10.0)
                self.assertIsNotNone(spec["motion_contrast_db"])
                probe = {
                    "status": "OK",
                    "rate_hz": rate,
                    "clean_sigint_exit": True,
                    "non_zero_frames": len(samples),
                    "spectrum": spec,
                }
                gates = acoustic_probe.evaluate_graduation_gates(
                    [], active_probe=probe
                )
                if moving:
                    self.assertGreaterEqual(spec["motion_contrast_db"], 10.0)
                    self.assertEqual(
                        gates["gate_2_signal_and_doppler"]["status"], "PASS"
                    )
                else:
                    self.assertLess(spec["motion_contrast_db"], 10.0)
                    self.assertEqual(
                        gates["gate_2_signal_and_doppler"]["status"], "FAIL"
                    )

    def test_fmcw_low_frequency_200hz_ambient_tone_rejected_by_inband_edge_gate(self):
        rate = 48000
        sweep_frames = 4800
        edge_len = sweep_frames // 8
        for mode in ("interior_burst", "continuous"):
            for moving in (True, False):
                base = self._make_fmcw_samples(
                    sample_rate=rate,
                    duration_s=1.0,
                    offset_samples=0,
                    sigma=0.01,
                    moving=moving,
                )
                mixed = []
                for i, v in enumerate(base):
                    pos = i % sweep_frames
                    if mode == "continuous" or (
                        edge_len <= pos < sweep_frames - edge_len
                    ):
                        v = max(
                            -1.0,
                            min(
                                1.0,
                                v + 0.45 * math.sin(2.0 * math.pi * 200.0 * i / float(rate)),
                            ),
                        )
                    mixed.append(v)
                samples = self._quantize_samples(mixed)
                spec = acoustic_probe.analyze_fmcw(
                    samples,
                    sample_rate=rate,
                    freq_start_hz=19000.0,
                    freq_end_hz=21000.0,
                    sweep_s=0.1,
                )
                self.assertIsNotNone(spec)
                self.assertEqual(spec["sweeps_analyzed"], 10)
                self.assertGreaterEqual(spec["beat_snr_db"], 10.0)
                self.assertIsNotNone(spec["motion_contrast_db"])
                probe = {
                    "status": "OK",
                    "rate_hz": rate,
                    "clean_sigint_exit": True,
                    "non_zero_frames": len(samples),
                    "spectrum": spec,
                }
                gates = acoustic_probe.evaluate_graduation_gates([], active_probe=probe)
                if moving:
                    self.assertGreaterEqual(spec["motion_contrast_db"], 10.0)
                    self.assertEqual(
                        gates["gate_2_signal_and_doppler"]["status"], "PASS"
                    )
                else:
                    self.assertLess(spec["motion_contrast_db"], 10.0)
                    self.assertEqual(
                        gates["gate_2_signal_and_doppler"]["status"], "FAIL"
                    )

    def test_fmcw_combined_rolloff_agc_step_and_partial_boundary_sweeps(self):
        rate = 48000
        sweep_frames = 4800
        agc_gain = 10.0 ** (-4.0 / 20.0)
        for moving in (True, False):
            base = self._make_rolloff_fmcw_samples(
                sample_rate=rate,
                duration_s=0.85,
                f0=19000.0,
                f1=21000.0,
                sweep_s=0.1,
                rolloff_db=12.0,
                offset_samples=1234,
                sigma=0.01,
                moving=moving,
                preroll_s=0.1,
                trail_s=0.15,
            )
            # Apply an AGC step-down starting mid-capture after the first few sweeps
            step_start = 3 * sweep_frames
            stepped = [
                v * agc_gain if i >= step_start else v for i, v in enumerate(base)
            ]
            samples = self._quantize_samples(stepped)
            spec = acoustic_probe.analyze_fmcw(
                samples,
                sample_rate=rate,
                freq_start_hz=19000.0,
                freq_end_hz=21000.0,
                sweep_s=0.1,
            )
            self.assertIsNotNone(spec)
            self.assertGreaterEqual(spec["sweeps_analyzed"], 6)
            self.assertLessEqual(spec["sweeps_analyzed"], 8)
            self.assertGreaterEqual(spec["beat_snr_db"], 10.0)
            self.assertIsNotNone(spec["motion_contrast_db"])
            probe = {
                "status": "OK",
                "rate_hz": rate,
                "clean_sigint_exit": True,
                "non_zero_frames": len(samples),
                "spectrum": spec,
            }
            gates = acoustic_probe.evaluate_graduation_gates([], active_probe=probe)
            if moving:
                self.assertGreaterEqual(spec["motion_contrast_db"], 10.0)
                self.assertEqual(
                    gates["gate_2_signal_and_doppler"]["status"], "PASS"
                )
            else:
                self.assertLess(spec["motion_contrast_db"], 10.0)
                self.assertEqual(
                    gates["gate_2_signal_and_doppler"]["status"], "FAIL"
                )

    def test_fmcw_all_sweeps_missing_trailing_edge_fall_back_to_single_sweep(self):
        rate = 48000
        sweep_frames = 4800
        base = self._make_fmcw_samples(
            sample_rate=rate,
            duration_s=0.8,
            offset_samples=0,
            sigma=0.0,
            moving=True,
        )
        # Zero out the trailing 25% of every sweep so none has a valid trailing edge
        truncated = [
            0.0 if (i % sweep_frames) >= int(sweep_frames * 0.75) else v
            for i, v in enumerate(base)
        ]
        spec = acoustic_probe.analyze_fmcw(
            truncated,
            sample_rate=rate,
            freq_start_hz=19000.0,
            freq_end_hz=21000.0,
            sweep_s=0.1,
        )
        self.assertIsNotNone(spec)
        self.assertEqual(spec["sweeps_analyzed"], 1)
        self.assertIsNone(spec["motion_contrast_db"])
        probe = {
            "status": "OK",
            "rate_hz": rate,
            "clean_sigint_exit": True,
            "non_zero_frames": len(truncated),
            "spectrum": spec,
        }
        gates = acoustic_probe.evaluate_graduation_gates([], active_probe=probe)
        self.assertEqual(gates["gate_2_signal_and_doppler"]["status"], "FAIL")

    def test_fmcw_steep_rolloff_excludes_preroll_partial_boundary_sweeps(self):
        rate = 48000
        for rolloff_db, knee_hz, sigma in (
            (0.0, 20500.0, 0.005),
            (35.0, None, 0.01),
        ):
            for moving in (True, False):
                samples = self._make_rolloff_fmcw_samples(
                    sample_rate=rate,
                    duration_s=0.85,
                    f0=19000.0,
                    f1=21000.0,
                    sweep_s=0.1,
                    rolloff_db=rolloff_db,
                    knee_hz=knee_hz,
                    knee_slope_db_per_khz=60.0,
                    offset_samples=1234,
                    sigma=sigma,
                    moving=moving,
                    preroll_s=0.1,
                    trail_s=0.15,
                )
                spec = acoustic_probe.analyze_fmcw(
                    samples,
                    sample_rate=rate,
                    freq_start_hz=19000.0,
                    freq_end_hz=21000.0,
                    sweep_s=0.1,
                )
                self.assertIsNotNone(spec)
                # Pre-roll + trailing silence + partial boundary sweeps must be excluded
                self.assertGreaterEqual(spec["sweeps_analyzed"], 6)
                self.assertLessEqual(spec["sweeps_analyzed"], 8)
                self.assertGreaterEqual(spec["beat_snr_db"], 10.0)
                self.assertIsNotNone(spec["motion_contrast_db"])
                probe = {
                    "status": "OK",
                    "rate_hz": rate,
                    "clean_sigint_exit": True,
                    "non_zero_frames": len(samples),
                    "spectrum": spec,
                }
                gates = acoustic_probe.evaluate_graduation_gates(
                    [], active_probe=probe
                )
                if moving:
                    self.assertGreaterEqual(spec["motion_contrast_db"], 10.0)
                    self.assertEqual(
                        gates["gate_2_signal_and_doppler"]["status"], "PASS"
                    )
                else:
                    self.assertLess(spec["motion_contrast_db"], 10.0)
                    self.assertEqual(
                        gates["gate_2_signal_and_doppler"]["status"], "FAIL"
                    )

    def test_fmcw_noisy_zeroed_and_awgn_trailing_edge_fall_back_to_single_sweep(self):
        rate = 48000
        sweep_frames = 4800
        base = self._make_fmcw_samples(
            sample_rate=rate,
            duration_s=0.8,
            offset_samples=0,
            sigma=0.0,
            moving=True,
        )
        for mode in ("zeroed_noisy", "awgn_only_trail"):
            rng = random.Random(101)
            raw = []
            for i, v in enumerate(base):
                in_trail = (i % sweep_frames) >= int(sweep_frames * 0.75)
                if in_trail:
                    raw.append(0.0 if mode == "zeroed_noisy" else rng.gauss(0.0, 0.01))
                else:
                    raw.append(v + rng.gauss(0.0, 0.01))
            samples = self._quantize_samples(raw)
            spec = acoustic_probe.analyze_fmcw(
                samples,
                sample_rate=rate,
                freq_start_hz=19000.0,
                freq_end_hz=21000.0,
                sweep_s=0.1,
            )
            self.assertIsNotNone(spec)
            self.assertEqual(spec["sweeps_analyzed"], 1)
            self.assertIsNone(spec["motion_contrast_db"])
            probe = {
                "status": "OK",
                "rate_hz": rate,
                "clean_sigint_exit": True,
                "non_zero_frames": len(samples),
                "spectrum": spec,
            }
            gates = acoustic_probe.evaluate_graduation_gates([], active_probe=probe)
            self.assertEqual(gates["gate_2_signal_and_doppler"]["status"], "FAIL")

    def test_inband_segment_energy_short_segment_and_short_sweep_safe(self):
        win = acoustic_probe._hann_window(24)
        inv_sum_sq = 1.0 / (sum(win) ** 2)
        # Empty segment
        self.assertEqual(
            acoustic_probe._inband_segment_energy([], 0, 0, win, inv_sum_sq), 0.0
        )
        # Segment shorter than block_len falls back cleanly to direct mean power
        short_sig = [complex(0.5, 0.0)] * 8
        self.assertAlmostEqual(
            acoustic_probe._inband_segment_energy(short_sig, 0, 8, win, inv_sum_sq),
            0.25,
            places=6,
        )
        # Short synthetic sweep (sweep_frames == 64) analyzes cleanly without ZeroDivisionError
        rate = 16000
        sweep_s = 64.0 / float(rate)
        samples = self._make_fmcw_samples(
            sample_rate=rate,
            duration_s=6.0 * sweep_s,
            f0=4000.0,
            f1=6000.0,
            sweep_s=sweep_s,
            sigma=0.0,
            moving=False,
        )
        spec = acoustic_probe.analyze_fmcw(
            samples,
            sample_rate=rate,
            freq_start_hz=4000.0,
            freq_end_hz=6000.0,
            sweep_s=sweep_s,
            beat_min_hz=250.0,
            beat_max_hz=1000.0,
            noise_lo_hz=1200.0,
            noise_hi_hz=3000.0,
        )
        self.assertIsNotNone(spec)
        self.assertGreaterEqual(spec["sweeps_analyzed"], 1)

    def test_coherent_segment_power_edge_cases_and_noise_expectation(self):
        rate = 48000
        seg_len = 300
        win = acoustic_probe._hann_window(seg_len)
        win_norm = sum(w * w for w in win)

        # Empty segment returns 0.0
        self.assertEqual(
            acoustic_probe._coherent_segment_power([], 0, 0, win, win_norm, 200.0, rate),
            0.0,
        )
        # seg_len < 2 falls back cleanly to mean squared sample power
        single = [complex(0.3, -0.4)]
        self.assertAlmostEqual(
            acoustic_probe._coherent_segment_power(
                single, 0, 1, [1.0], 1.0, 200.0, rate
            ),
            0.25,
            places=6,
        )

        # Coherent complex exponential at freq_hz integrates with full Hann gain
        freq_hz = 320.0
        amp = 0.25
        tone = [
            complex(
                amp * math.cos(2.0 * math.pi * freq_hz * j / float(rate)),
                amp * math.sin(2.0 * math.pi * freq_hz * j / float(rate)),
            )
            for j in range(seg_len)
        ]
        expected_peak = (amp * sum(win)) ** 2 / win_norm
        on_freq = acoustic_probe._coherent_segment_power(
            tone, 0, seg_len, win, win_norm, freq_hz, rate
        )
        off_freq = acoustic_probe._coherent_segment_power(
            tone, 0, seg_len, win, win_norm, 1600.0, rate
        )
        self.assertAlmostEqual(on_freq, expected_peak, places=5)
        self.assertLess(off_freq, expected_peak * 1e-4)

        # White-noise expectation matches per-sample variance (same as noise_floor_m)
        rng = random.Random(2026)
        sigma = 0.1
        trials = 80
        mean_pow = 0.0
        for _ in range(trials):
            # Real white noise multiplied by unit-modulus chirp has E[|c|^2] = sigma^2
            noise = [
                rng.gauss(0.0, sigma) * complex(math.cos(0.37 * j), math.sin(0.37 * j))
                for j in range(seg_len)
            ]
            mean_pow += acoustic_probe._coherent_segment_power(
                noise, 0, seg_len, win, win_norm, 200.0, rate
            )
        mean_pow /= float(trials)
        self.assertGreater(mean_pow, 0.65 * sigma * sigma)
        self.assertLess(mean_pow, 1.35 * sigma * sigma)

    def _make_flat_fmcw_amp_samples(
        self,
        sample_rate=48000,
        n_sweeps=8,
        f0=19000.0,
        f1=21000.0,
        sweep_s=0.05,
        amp=0.05,
        sigma=0.1,
        moving=False,
        moving_amp=0.04,
        offset_samples=0,
        preroll_s=0.0,
        trail_s=0.0,
        seed=303,
    ):
        sweep_frames = int(round(sample_rate * sweep_s))
        n_pre = int(round(sample_rate * preroll_s))
        n_act = n_sweeps * sweep_frames
        n_tr = int(round(sample_rate * trail_s))
        t_sweep = sweep_frames / float(sample_rate)
        k = (f1 - f0) / t_sweep
        rng = random.Random(seed)
        raw = []
        for i in range(n_pre + n_act + n_tr):
            v = 0.0
            if n_pre <= i < n_pre + n_act:
                j = i - n_pre
                t = ((j - offset_samples) % sweep_frames) / float(sample_rate)
                v = amp * math.sin(2.0 * math.pi * (f0 * t + 0.5 * k * t * t))
                if moving:
                    t_abs = j / float(sample_rate)
                    tau = (
                        2.0
                        * (0.6 + 0.4 * t_abs)
                        / acoustic_probe.SPEED_OF_SOUND_M_S
                    )
                    t_d = ((j - offset_samples) / float(sample_rate) - tau) % t_sweep
                    v += moving_amp * math.sin(
                        2.0 * math.pi * (f0 * t_d + 0.5 * k * t_d * t_d)
                    )
            if sigma > 0.0:
                v += rng.gauss(0.0, sigma)
            raw.append(v)
        return self._quantize_samples(raw)

    def test_fmcw_moderate_beat_snr_preserves_all_sweeps_and_passes_gate2(self):
        rate = 48000
        sweep_s = 0.05
        sigma = 0.1
        # Flat-response 50 ms sweeps (2400 samples) across ~14 dB to ~23 dB beat SNR
        for idx, amp in enumerate((0.03, 0.04, 0.05, 0.06)):
            samples = self._make_flat_fmcw_amp_samples(
                sample_rate=rate,
                n_sweeps=8,
                sweep_s=sweep_s,
                amp=amp,
                sigma=sigma,
                moving=False,
                seed=400 + idx,
            )
            spec = acoustic_probe.analyze_fmcw(
                samples,
                sample_rate=rate,
                freq_start_hz=19000.0,
                freq_end_hz=21000.0,
                sweep_s=sweep_s,
            )
            self.assertIsNotNone(spec)
            if amp >= 0.05:
                self.assertEqual(spec["sweeps_analyzed"], 8)
            else:
                self.assertGreaterEqual(spec["sweeps_analyzed"], 2)
            self.assertGreaterEqual(spec["beat_snr_db"], 13.5)
            self.assertLessEqual(spec["beat_snr_db"], 24.5)
            self.assertIsNotNone(spec["motion_contrast_db"])
            self.assertLess(spec["motion_contrast_db"], 10.0)
            probe = {
                "status": "OK",
                "rate_hz": rate,
                "clean_sigint_exit": True,
                "non_zero_frames": len(samples),
                "spectrum": spec,
            }
            gates = acoustic_probe.evaluate_graduation_gates([], active_probe=probe)
            self.assertEqual(gates["gate_2_signal_and_doppler"]["status"], "FAIL")

        # Moving target at amp=0.05 (sigma=0.1) must retain all 8 sweeps and PASS Gate 2
        mov_samples = self._make_flat_fmcw_amp_samples(
            sample_rate=rate,
            n_sweeps=8,
            sweep_s=sweep_s,
            amp=0.05,
            sigma=sigma,
            moving=True,
            moving_amp=0.04,
            seed=450,
        )
        mov_spec = acoustic_probe.analyze_fmcw(
            mov_samples,
            sample_rate=rate,
            freq_start_hz=19000.0,
            freq_end_hz=21000.0,
            sweep_s=sweep_s,
        )
        self.assertIsNotNone(mov_spec)
        self.assertEqual(mov_spec["sweeps_analyzed"], 8)
        self.assertGreaterEqual(mov_spec["beat_snr_db"], 14.0)
        self.assertIsNotNone(mov_spec["motion_contrast_db"])
        self.assertGreaterEqual(mov_spec["motion_contrast_db"], 10.0)
        mov_probe = {
            "status": "OK",
            "rate_hz": rate,
            "clean_sigint_exit": True,
            "non_zero_frames": len(mov_samples),
            "spectrum": mov_spec,
        }
        mov_gates = acoustic_probe.evaluate_graduation_gates([], active_probe=mov_probe)
        self.assertEqual(mov_gates["gate_2_signal_and_doppler"]["status"], "PASS")

    def test_fmcw_moderate_snr_rejects_truncated_noise_partial_and_ambient_200hz(self):
        rate = 48000
        sweep_s = 0.05
        sweep_frames = int(round(rate * sweep_s))
        base = self._make_flat_fmcw_amp_samples(
            sample_rate=rate,
            n_sweeps=8,
            sweep_s=sweep_s,
            amp=0.05,
            sigma=0.0,
            moving=True,
            moving_amp=0.04,
            seed=501,
        )

        # Truncated, AWGN-only trailing edge, and 200 Hz ambient-tone trailing edge must be rejected
        for mode in ("truncated", "awgn_only", "ambient_200hz"):
            rng = random.Random(510)
            raw = []
            for i, v in enumerate(base):
                in_trail = (i % sweep_frames) >= int(sweep_frames * 0.75)
                if in_trail:
                    if mode == "truncated":
                        raw.append(0.0)
                    elif mode == "awgn_only":
                        raw.append(rng.gauss(0.0, 0.1))
                    else:
                        t = i / float(rate)
                        raw.append(
                            0.35 * math.sin(2.0 * math.pi * 200.0 * t)
                            + rng.gauss(0.0, 0.1)
                        )
                else:
                    raw.append(v + rng.gauss(0.0, 0.1))
            samples = self._quantize_samples(raw)
            spec = acoustic_probe.analyze_fmcw(
                samples,
                sample_rate=rate,
                freq_start_hz=19000.0,
                freq_end_hz=21000.0,
                sweep_s=sweep_s,
            )
            self.assertIsNotNone(spec)
            self.assertEqual(spec["sweeps_analyzed"], 1)
            self.assertIsNone(spec["motion_contrast_db"])
            probe = {
                "status": "OK",
                "rate_hz": rate,
                "clean_sigint_exit": True,
                "non_zero_frames": len(samples),
                "spectrum": spec,
            }
            gates = acoustic_probe.evaluate_graduation_gates([], active_probe=probe)
            self.assertEqual(gates["gate_2_signal_and_doppler"]["status"], "FAIL")

        # Partial boundary sweeps with pre-roll and trailing silence must be excluded
        for moving in (True, False):
            partial_samples = self._make_flat_fmcw_amp_samples(
                sample_rate=rate,
                n_sweeps=8,
                sweep_s=sweep_s,
                amp=0.05,
                sigma=0.1,
                moving=moving,
                moving_amp=0.025,
                offset_samples=617,
                preroll_s=0.075,
                trail_s=0.075,
                seed=520 + int(moving),
            )
            spec = acoustic_probe.analyze_fmcw(
                partial_samples,
                sample_rate=rate,
                freq_start_hz=19000.0,
                freq_end_hz=21000.0,
                sweep_s=sweep_s,
            )
            self.assertIsNotNone(spec)
            self.assertGreaterEqual(spec["sweeps_analyzed"], 6)
            self.assertLessEqual(spec["sweeps_analyzed"], 8)
            self.assertIsNotNone(spec["motion_contrast_db"])
            probe = {
                "status": "OK",
                "rate_hz": rate,
                "clean_sigint_exit": True,
                "non_zero_frames": len(partial_samples),
                "spectrum": spec,
            }
            gates = acoustic_probe.evaluate_graduation_gates([], active_probe=probe)
            if moving:
                self.assertGreaterEqual(spec["motion_contrast_db"], 10.0)
                self.assertEqual(
                    gates["gate_2_signal_and_doppler"]["status"], "PASS"
                )
            else:
                self.assertLess(spec["motion_contrast_db"], 10.0)
                self.assertEqual(
                    gates["gate_2_signal_and_doppler"]["status"], "FAIL"
                )

    def test_fmcw_ambient_ultrasonic_tones_fail_closed_without_chirp_sync(self):
        rate = 48000
        n = int(round(rate * 1.5))
        for tone_hz in (19503.0, 19753.0):
            rng = random.Random(int(tone_hz))
            raw = [
                0.05 * math.sin(2.0 * math.pi * tone_hz * (i / float(rate)))
                + rng.gauss(0.0, 0.002)
                for i in range(n)
            ]
            samples = self._quantize_samples(raw)
            spec = acoustic_probe.analyze_fmcw(
                samples,
                sample_rate=rate,
                freq_start_hz=19000.0,
                freq_end_hz=21000.0,
                sweep_s=0.1,
            )
            self.assertIsNotNone(spec)
            self.assertFalse(spec["chirp_synced"])
            self.assertLess(
                spec["sync_peak_ratio"], acoustic_probe.FMCW_MIN_SYNC_PEAK_RATIO
            )
            self.assertIsNotNone(spec["beat_snr_db"])
            self.assertIsNone(spec["motion_peak_hz"])
            self.assertIsNone(spec["motion_range_m"])
            self.assertIsNone(spec["motion_noise_floor_power"])
            self.assertIsNone(spec["motion_contrast_db"])

            probe = {
                "status": "OK",
                "rate_hz": rate,
                "clean_sigint_exit": True,
                "non_zero_frames": n,
                "spectrum": spec,
            }
            gates = acoustic_probe.evaluate_graduation_gates([], active_probe=probe)
            self.assertEqual(gates["gate_2_signal_and_doppler"]["status"], "FAIL")

    def test_evaluate_graduation_gates_enforces_fmcw_chirp_sync(self):
        def _probe(spectrum):
            return {
                "status": "OK",
                "rate_hz": 48000,
                "clean_sigint_exit": True,
                "non_zero_frames": 48000,
                "spectrum": spectrum,
            }

        # Explicit chirp_synced=False must fail even with high SNR/contrast and sync_peak_ratio
        gates_unsynced_flag = acoustic_probe.evaluate_graduation_gates(
            [],
            active_probe=_probe(
                {
                    "analysis_mode": acoustic_probe.ANALYSIS_MODE_FMCW_DECHIRP,
                    "sweeps_analyzed": 8,
                    "sync_peak_ratio": 12.0,
                    "chirp_synced": False,
                    "beat_snr_db": 42.0,
                    "motion_contrast_db": 42.0,
                }
            ),
        )
        self.assertEqual(
            gates_unsynced_flag["gate_2_signal_and_doppler"]["status"], "FAIL"
        )
        self.assertIn(
            "chirp-synchronized",
            gates_unsynced_flag["gate_2_signal_and_doppler"]["requirement"],
        )

        # sync_peak_ratio below threshold must fail whether chirp_synced is omitted or True
        for extra in ({}, {"chirp_synced": True}):
            spec = {
                "analysis_mode": acoustic_probe.ANALYSIS_MODE_FMCW_DECHIRP,
                "sweeps_analyzed": 8,
                "sync_peak_ratio": acoustic_probe.FMCW_MIN_SYNC_PEAK_RATIO - 0.1,
                "beat_snr_db": 42.0,
                "motion_contrast_db": 42.0,
            }
            spec.update(extra)
            gates_low_ratio = acoustic_probe.evaluate_graduation_gates(
                [], active_probe=_probe(spec)
            )
            self.assertEqual(
                gates_low_ratio["gate_2_signal_and_doppler"]["status"], "FAIL"
            )

        # Omitting both chirp_synced and sync_peak_ratio must fail closed
        gates_missing_sync = acoustic_probe.evaluate_graduation_gates(
            [],
            active_probe=_probe(
                {
                    "analysis_mode": acoustic_probe.ANALYSIS_MODE_FMCW_DECHIRP,
                    "sweeps_analyzed": 8,
                    "beat_snr_db": 42.0,
                    "motion_contrast_db": 42.0,
                }
            ),
        )
        self.assertEqual(
            gates_missing_sync["gate_2_signal_and_doppler"]["status"], "FAIL"
        )

        # Synchronized payload with chirp_synced=True and ratio >= threshold passes
        gates_synced = acoustic_probe.evaluate_graduation_gates(
            [],
            active_probe=_probe(
                {
                    "analysis_mode": acoustic_probe.ANALYSIS_MODE_FMCW_DECHIRP,
                    "sweeps_analyzed": 8,
                    "sync_peak_ratio": acoustic_probe.FMCW_MIN_SYNC_PEAK_RATIO,
                    "chirp_synced": True,
                    "beat_snr_db": 25.0,
                    "motion_contrast_db": 18.0,
                }
            ),
        )
        self.assertEqual(gates_synced["gate_2_signal_and_doppler"]["status"], "PASS")

        # Saved legacy payload omitting chirp_synced passes when sync_peak_ratio >= threshold
        gates_legacy_synced = acoustic_probe.evaluate_graduation_gates(
            [],
            active_probe=_probe(
                {
                    "analysis_mode": acoustic_probe.ANALYSIS_MODE_FMCW_DECHIRP,
                    "sweeps_analyzed": 8,
                    "sync_peak_ratio": acoustic_probe.FMCW_MIN_SYNC_PEAK_RATIO + 2.0,
                    "beat_snr_db": 25.0,
                    "motion_contrast_db": 18.0,
                }
            ),
        )
        self.assertEqual(
            gates_legacy_synced["gate_2_signal_and_doppler"]["status"], "PASS"
        )


class TestCwSteadyStateIsolation(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_cw_iso_test_")
        self.lock_path = os.path.join(self.tmpdir, "alsa_pcm0c8.lock")
        acoustic_probe.reset_stop_flag()

    def tearDown(self):
        acoustic_probe.reset_stop_flag()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    @staticmethod
    def _make_cw_samples(
        sample_rate=48000,
        duration_s=1.5,
        carrier_hz=19000.0,
        carrier_amp=0.4,
        preroll_s=0.0,
        postroll_s=0.0,
        ramp_s=0.0,
        doppler_hz=None,
        doppler_amp=0.1,
        fade_hz=0.0,
        fade_depth=0.0,
        agc_ratio=1.0,
        agc_at_s=None,
        sigma=0.01,
        seed=42,
    ):
        rng = random.Random(seed)
        n = int(round(sample_rate * duration_s))
        n_pre = int(round(sample_rate * preroll_s))
        n_post = int(round(sample_rate * postroll_s))
        n_ramp = int(round(sample_rate * ramp_s))
        n_active_end = n - n_post
        n_agc = int(round(sample_rate * agc_at_s)) if agc_at_s is not None else n
        aligned_hz = acoustic_probe.align_carrier_to_fft_bin(carrier_hz, sample_rate)
        out = []
        for i in range(n):
            v = 0.0
            if n_pre <= i < n_active_end:
                env = 1.0
                if n_ramp > 0 and (i - n_pre) < n_ramp:
                    env = (i - n_pre) / float(n_ramp)
                t = (i - n_pre) / float(sample_rate)
                if fade_hz > 0.0 and fade_depth > 0.0:
                    env *= 1.0 - fade_depth * 0.5 * (
                        1.0 - math.cos(2.0 * math.pi * fade_hz * t)
                    )
                if agc_ratio != 1.0 and i >= n_agc:
                    env *= agc_ratio
                v += env * carrier_amp * math.sin(2.0 * math.pi * aligned_hz * t)
                if doppler_hz is not None:
                    v += env * doppler_amp * math.sin(
                        2.0 * math.pi * (aligned_hz + doppler_hz) * t
                    )
            if sigma > 0.0:
                v += rng.gauss(0.0, sigma)
            s = int(max(-32767, min(32767, round(v * 32767.0))))
            out.append(s / 32768.0)
        return out

    def test_stationary_cw_with_preroll_fails_gate2_at_48k_and_96k(self):
        for rate in (48000, 96000):
            for preroll_s in (0.10, 0.25, 0.45):
                for sigma in (0.0, 0.01):
                    samples = self._make_cw_samples(
                        sample_rate=rate,
                        duration_s=1.5,
                        preroll_s=preroll_s,
                        sigma=sigma,
                        seed=100 + rate + int(preroll_s * 1000),
                    )
                    spec_raw = acoustic_probe.analyze_spectrum(
                        samples,
                        sample_rate=rate,
                        carrier_hz=19000.0,
                        isolate_steady_state=False,
                    )
                    self.assertIsNotNone(spec_raw)
                    # Confirm the un-isolated capture suffers onset leakage into Doppler band
                    self.assertGreaterEqual(spec_raw["doppler"]["dominant_snr_db"], 10.0)

                    spec_iso = acoustic_probe.analyze_spectrum(
                        samples,
                        sample_rate=rate,
                        carrier_hz=19000.0,
                        isolate_steady_state=True,
                    )
                    self.assertIsNotNone(spec_iso)
                    self.assertGreater(spec_iso["snr_db"], 25.0)
                    self.assertLess(spec_iso["doppler"]["dominant_snr_db"], 10.0)

                    probe = {
                        "status": "OK",
                        "rate_hz": rate,
                        "clean_sigint_exit": True,
                        "non_zero_frames": len(samples),
                        "spectrum": spec_iso,
                    }
                    gates = acoustic_probe.evaluate_graduation_gates([], active_probe=probe)
                    self.assertEqual(gates["gate_2_signal_and_doppler"]["status"], "FAIL")

    def test_moving_cw_with_preroll_passes_gate2_at_48k_and_96k(self):
        for rate in (48000, 96000):
            for preroll_s, doppler_hz in ((0.15, 85.0), (0.35, -90.0), (0.45, 30.0)):
                samples = self._make_cw_samples(
                    sample_rate=rate,
                    duration_s=1.5,
                    preroll_s=preroll_s,
                    doppler_hz=doppler_hz,
                    doppler_amp=0.1,
                    sigma=0.01,
                    seed=200 + rate + int(abs(doppler_hz)),
                )
                spec = acoustic_probe.analyze_spectrum(
                    samples,
                    sample_rate=rate,
                    carrier_hz=19000.0,
                    isolate_steady_state=True,
                )
                self.assertIsNotNone(spec)
                self.assertGreaterEqual(spec["snr_db"], 25.0)
                self.assertGreaterEqual(spec["doppler"]["dominant_snr_db"], 15.0)
                self.assertAlmostEqual(
                    spec["doppler"]["dominant_shift_hz"], doppler_hz, delta=10.0
                )

                probe = {
                    "status": "OK",
                    "rate_hz": rate,
                    "clean_sigint_exit": True,
                    "non_zero_frames": len(samples),
                    "spectrum": spec,
                }
                gates = acoustic_probe.evaluate_graduation_gates([], active_probe=probe)
                self.assertEqual(gates["gate_2_signal_and_doppler"]["status"], "PASS")

    def test_ramped_onset_and_trailing_silence(self):
        for ramp_s in (0.04, 0.08):
            stationary = self._make_cw_samples(
                sample_rate=48000,
                duration_s=1.5,
                preroll_s=0.20,
                postroll_s=0.20,
                ramp_s=ramp_s,
                sigma=0.01,
                seed=301,
            )
            spec_stat = acoustic_probe.analyze_spectrum(
                stationary,
                sample_rate=48000,
                carrier_hz=19000.0,
                isolate_steady_state=True,
            )
            self.assertIsNotNone(spec_stat)
            self.assertGreater(spec_stat["snr_db"], 25.0)
            self.assertLess(spec_stat["doppler"]["dominant_snr_db"], 10.0)

            moving = self._make_cw_samples(
                sample_rate=48000,
                duration_s=1.5,
                preroll_s=0.20,
                postroll_s=0.20,
                ramp_s=ramp_s,
                doppler_hz=75.0,
                doppler_amp=0.1,
                sigma=0.01,
                seed=302,
            )
            spec_mov = acoustic_probe.analyze_spectrum(
                moving,
                sample_rate=48000,
                carrier_hz=19000.0,
                isolate_steady_state=True,
            )
            self.assertIsNotNone(spec_mov)
            self.assertGreaterEqual(spec_mov["doppler"]["dominant_snr_db"], 15.0)
            self.assertAlmostEqual(
                spec_mov["doppler"]["dominant_shift_hz"], 75.0, delta=10.0
            )

    def test_continuous_capture_skips_edge_trimming(self):
        samples = self._make_cw_samples(
            sample_rate=48000,
            duration_s=0.6,
            preroll_s=0.0,
            postroll_s=0.0,
            sigma=0.01,
            seed=401,
        )
        isolated = acoustic_probe._isolate_cw_steady_state(samples, 48000, 19000.0)
        self.assertIs(isolated, samples)

        spec_default = acoustic_probe.analyze_spectrum(
            samples, sample_rate=48000, carrier_hz=19000.0, isolate_steady_state=False
        )
        spec_iso = acoustic_probe.analyze_spectrum(
            samples, sample_rate=48000, carrier_hz=19000.0, isolate_steady_state=True
        )
        self.assertEqual(spec_iso, spec_default)

    def test_noise_only_silent_and_short_burst_return_none_under_isolation(self):
        # All-zero capture
        zeros = [0.0] * 48000
        self.assertIsNone(
            acoustic_probe.analyze_spectrum(
                zeros, sample_rate=48000, carrier_hz=19000.0, isolate_steady_state=True
            )
        )

        # Ambient white noise with no CW carrier
        rng = random.Random(501)
        noise = [rng.gauss(0.0, 0.05) for _ in range(48000)]
        self.assertIsNone(
            acoustic_probe.analyze_spectrum(
                noise, sample_rate=48000, carrier_hz=19000.0, isolate_steady_state=True
            )
        )
        # Passive mode (default isolate_steady_state=False) remains unchanged
        passive_spec = acoustic_probe.analyze_spectrum(
            noise, sample_rate=48000, carrier_hz=19000.0
        )
        self.assertIsNotNone(passive_spec)
        self.assertLess(passive_spec["snr_db"], 10.0)

        # Short transient burst (100 ms pre-roll + 30 ms tone + 100 ms post-roll):
        # fewer than 64 steady-state samples remain after guard trimming
        short_burst = self._make_cw_samples(
            sample_rate=48000,
            duration_s=0.23,
            preroll_s=0.10,
            postroll_s=0.10,
            sigma=0.0,
            seed=502,
        )
        self.assertIsNone(
            acoustic_probe.analyze_spectrum(
                short_burst,
                sample_rate=48000,
                carrier_hz=19000.0,
                isolate_steady_state=True,
            )
        )

    def test_run_capture_probe_passive_vs_active_cw_preroll_gate2(self):
        stub_play = _write_executable(
            os.path.join(self.tmpdir, "stub_play_cw.py"),
            "#!/usr/bin/env python3\nimport time\ntime.sleep(5)\n",
        )

        def _make_preroll_cap(name, doppler_hz=None):
            dop_line = (
                "        v += 0.1 * math.sin(2.0 * math.pi * (carrier + %r) * t)\n"
                % doppler_hz
                if doppler_hz is not None
                else ""
            )
            return _write_executable(
                os.path.join(self.tmpdir, name),
                "#!/usr/bin/env python3\n"
                "import math, random, signal, struct, sys, time, wave\n"
                "args = sys.argv[1:]\n"
                "out = args[0]\n"
                "rate = int(args[args.index('-r') + 1])\n"
                "ch = int(args[args.index('-c') + 1])\n"
                "running = True\n"
                "def on_int(s, f):\n"
                "    global running\n"
                "    running = False\n"
                "signal.signal(signal.SIGINT, on_int)\n"
                "with wave.open(out, 'wb') as wf:\n"
                "    wf.setnchannels(ch); wf.setsampwidth(2); wf.setframerate(rate)\n"
                "    wf.writeframes(b'')\n"
                "while running:\n"
                "    time.sleep(0.01)\n"
                "rng = random.Random(601)\n"
                "n = int(round(rate * 1.2))\n"
                "n_pre = int(round(rate * 0.25))\n"
                "carrier = 19000.0\n"
                "vals = []\n"
                "for i in range(n):\n"
                "    v = rng.gauss(0.0, 0.01)\n"
                "    if i >= n_pre:\n"
                "        t = (i - n_pre) / float(rate)\n"
                "        v += 0.4 * math.sin(2.0 * math.pi * carrier * t)\n"
                + dop_line
                + "    s = int(max(-32767, min(32767, round(v * 32767.0))))\n"
                "    for _ in range(ch):\n"
                "        vals.append(s)\n"
                "with wave.open(out, 'wb') as wf:\n"
                "    wf.setnchannels(ch); wf.setsampwidth(2); wf.setframerate(rate)\n"
                "    wf.writeframes(struct.pack('<%dh' % len(vals), *vals))\n"
                "sys.exit(0)\n",
            )

        stationary_cap = _make_preroll_cap("stub_cap_stat_preroll.py", doppler_hz=None)
        moving_cap = _make_preroll_cap("stub_cap_mov_preroll.py", doppler_hz=85.0)

        # Active CW stationary capture with 250 ms pre-roll must FAIL Gate 2
        res_stat = acoustic_probe.run_capture_probe(
            rate=48000,
            channels=1,
            window_s=0.1,
            carrier_hz=19000.0,
            active_mode=True,
            stimulus_waveform="sine",
            tinycap_bin=stationary_cap,
            tinyplay_bin=stub_play,
            alsa_lock=self.lock_path,
        )
        self.assertEqual(res_stat["status"], "OK")
        self.assertIsNotNone(res_stat["spectrum"])
        self.assertGreater(res_stat["spectrum"]["snr_db"], 25.0)
        self.assertLess(res_stat["spectrum"]["doppler"]["dominant_snr_db"], 10.0)
        gates_stat = acoustic_probe.evaluate_graduation_gates([], active_probe=res_stat)
        self.assertEqual(gates_stat["gate_2_signal_and_doppler"]["status"], "FAIL")

        # Active CW moving capture with 250 ms pre-roll must PASS Gate 2
        res_mov = acoustic_probe.run_capture_probe(
            rate=48000,
            channels=1,
            window_s=0.1,
            carrier_hz=19000.0,
            active_mode=True,
            stimulus_waveform="sine",
            tinycap_bin=moving_cap,
            tinyplay_bin=stub_play,
            alsa_lock=self.lock_path,
        )
        self.assertEqual(res_mov["status"], "OK")
        self.assertIsNotNone(res_mov["spectrum"])
        self.assertGreaterEqual(res_mov["spectrum"]["doppler"]["dominant_snr_db"], 15.0)
        gates_mov = acoustic_probe.evaluate_graduation_gates([], active_probe=res_mov)
        self.assertEqual(gates_mov["gate_2_signal_and_doppler"]["status"], "PASS")

        # Passive mode invariance: active_mode=False does NOT enable steady-state slicing
        noise_cap = _write_executable(
            os.path.join(self.tmpdir, "stub_cap_passive_noise.py"),
            "#!/usr/bin/env python3\n"
            "import random, signal, struct, sys, time, wave\n"
            "args = sys.argv[1:]\n"
            "out = args[0]\n"
            "rate = int(args[args.index('-r') + 1])\n"
            "ch = int(args[args.index('-c') + 1])\n"
            "running = True\n"
            "def on_int(s, f):\n"
            "    global running\n"
            "    running = False\n"
            "signal.signal(signal.SIGINT, on_int)\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(ch); wf.setsampwidth(2); wf.setframerate(rate)\n"
            "    wf.writeframes(b'')\n"
            "while running:\n"
            "    time.sleep(0.01)\n"
            "rng = random.Random(602)\n"
            "n = int(round(rate * 0.5))\n"
            "vals = [int(max(-32767, min(32767, round(rng.gauss(0.0, 0.05) * 32767.0)))) for _ in range(n)]\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(ch); wf.setsampwidth(2); wf.setframerate(rate)\n"
            "    wf.writeframes(struct.pack('<%dh' % len(vals), *vals))\n"
            "sys.exit(0)\n",
        )
        res_passive = acoustic_probe.run_capture_probe(
            rate=48000,
            channels=1,
            window_s=0.1,
            carrier_hz=19000.0,
            active_mode=False,
            tinycap_bin=noise_cap,
            alsa_lock=self.lock_path,
        )
        self.assertEqual(res_passive["status"], "OK")
        self.assertIsNotNone(res_passive["spectrum"])
        self.assertLess(res_passive["spectrum"]["snr_db"], 10.0)

    def test_moderate_snr_cw_preserves_full_fft_and_gate2(self):
        # 12-16 dB Welch SNR moving CW captures at 48 kHz, continuous and with 250 ms pre-roll
        for preroll_s in (0.0, 0.25):
            for idx, (carrier_amp, doppler_amp) in enumerate(
                ((0.0052, 0.0048), (0.0062, 0.0052), (0.0075, 0.0060))
            ):
                samples = self._make_cw_samples(
                    sample_rate=48000,
                    duration_s=2.0,
                    carrier_amp=carrier_amp,
                    preroll_s=preroll_s,
                    doppler_hz=75.0,
                    doppler_amp=doppler_amp,
                    sigma=0.05,
                    seed=700 + idx + int(preroll_s * 100),
                )
                spec = acoustic_probe.analyze_spectrum(
                    samples,
                    sample_rate=48000,
                    carrier_hz=19000.0,
                    isolate_steady_state=True,
                )
                self.assertIsNotNone(spec)
                self.assertEqual(spec["fft_size"], 16384)
                self.assertGreaterEqual(spec["snr_db"], 11.5)
                self.assertLessEqual(spec["snr_db"], 18.0)
                self.assertGreaterEqual(spec["doppler"]["dominant_snr_db"], 10.0)
                self.assertAlmostEqual(
                    spec["doppler"]["dominant_shift_hz"], 75.0, delta=10.0
                )

                probe = {
                    "status": "OK",
                    "rate_hz": 48000,
                    "clean_sigint_exit": True,
                    "non_zero_frames": len(samples),
                    "spectrum": spec,
                }
                gates = acoustic_probe.evaluate_graduation_gates([], active_probe=probe)
                self.assertEqual(gates["gate_2_signal_and_doppler"]["status"], "PASS")

    def test_multipath_fading_cw_bridges_nulls_and_passes_gate2(self):
        # 4-12 Hz multipath fading (fade_depth=0.85) at 48 kHz, continuous and with 250 ms pre-roll
        for preroll_s in (0.0, 0.25):
            for fade_hz in (4.0, 8.0, 10.0, 12.0):
                samples = self._make_cw_samples(
                    sample_rate=48000,
                    duration_s=2.0,
                    carrier_amp=0.4,
                    preroll_s=preroll_s,
                    doppler_hz=75.0,
                    doppler_amp=0.1,
                    fade_hz=fade_hz,
                    fade_depth=0.85,
                    sigma=0.01,
                    seed=800 + int(fade_hz) + int(preroll_s * 100),
                )
                isolated = acoustic_probe._isolate_cw_steady_state(
                    samples, 48000, 19000.0
                )
                self.assertIsNotNone(isolated)
                if preroll_s == 0.0:
                    self.assertIs(isolated, samples)
                else:
                    self.assertGreaterEqual(len(isolated), int(0.75 * len(samples)))

                spec = acoustic_probe.analyze_spectrum(
                    samples,
                    sample_rate=48000,
                    carrier_hz=19000.0,
                    isolate_steady_state=True,
                )
                self.assertIsNotNone(spec)
                self.assertEqual(spec["fft_size"], 16384)
                self.assertGreaterEqual(spec["snr_db"], 25.0)
                self.assertGreaterEqual(spec["doppler"]["dominant_snr_db"], 15.0)
                self.assertAlmostEqual(
                    spec["doppler"]["dominant_shift_hz"], 75.0, delta=10.0
                )

                probe = {
                    "status": "OK",
                    "rate_hz": 48000,
                    "clean_sigint_exit": True,
                    "non_zero_frames": len(samples),
                    "spectrum": spec,
                }
                gates = acoustic_probe.evaluate_graduation_gates([], active_probe=probe)
                self.assertEqual(gates["gate_2_signal_and_doppler"]["status"], "PASS")

    def test_mid_capture_agc_step_preserves_full_window_and_passes_gate2(self):
        # Mid-capture 2.5x and 0.4x AGC steps at 48 kHz, continuous and with 250 ms pre-roll
        for preroll_s in (0.0, 0.25):
            for idx, (carrier_amp, doppler_amp, agc_ratio) in enumerate(
                ((0.2, 0.05, 2.5), (0.4, 0.1, 0.4))
            ):
                samples = self._make_cw_samples(
                    sample_rate=48000,
                    duration_s=2.0,
                    carrier_amp=carrier_amp,
                    preroll_s=preroll_s,
                    doppler_hz=75.0,
                    doppler_amp=doppler_amp,
                    agc_ratio=agc_ratio,
                    agc_at_s=1.0,
                    sigma=0.01,
                    seed=900 + idx + int(preroll_s * 100),
                )
                isolated = acoustic_probe._isolate_cw_steady_state(
                    samples, 48000, 19000.0
                )
                self.assertIsNotNone(isolated)
                if preroll_s == 0.0:
                    self.assertIs(isolated, samples)
                else:
                    # Must retain both AGC halves (not drop 52% of samples)
                    self.assertGreaterEqual(len(isolated), int(0.75 * len(samples)))

                spec = acoustic_probe.analyze_spectrum(
                    samples,
                    sample_rate=48000,
                    carrier_hz=19000.0,
                    isolate_steady_state=True,
                )
                self.assertIsNotNone(spec)
                self.assertEqual(spec["fft_size"], 16384)
                self.assertGreaterEqual(spec["snr_db"], 25.0)
                self.assertGreaterEqual(spec["doppler"]["dominant_snr_db"], 15.0)
                self.assertAlmostEqual(
                    spec["doppler"]["dominant_shift_hz"], 75.0, delta=10.0
                )

                probe = {
                    "status": "OK",
                    "rate_hz": 48000,
                    "clean_sigint_exit": True,
                    "non_zero_frames": len(samples),
                    "spectrum": spec,
                }
                gates = acoustic_probe.evaluate_graduation_gates([], active_probe=probe)
                self.assertEqual(gates["gate_2_signal_and_doppler"]["status"], "PASS")

    def test_short_edge_preroll_stationary_cw_still_blocks_onset_leakage(self):
        # Short 20-40 ms silent pre-roll falls inside the boundary smoothing window
        for preroll_s in (0.02, 0.04):
            for sigma in (0.0, 0.01):
                samples = self._make_cw_samples(
                    sample_rate=48000,
                    duration_s=1.5,
                    preroll_s=preroll_s,
                    sigma=sigma,
                    seed=950 + int(preroll_s * 1000) + int(sigma * 100),
                )
                isolated = acoustic_probe._isolate_cw_steady_state(
                    samples, 48000, 19000.0
                )
                self.assertIsNotNone(isolated)
                self.assertLess(len(isolated), len(samples))

                spec = acoustic_probe.analyze_spectrum(
                    samples,
                    sample_rate=48000,
                    carrier_hz=19000.0,
                    isolate_steady_state=True,
                )
                self.assertIsNotNone(spec)
                self.assertEqual(spec["fft_size"], 16384)
                self.assertGreater(spec["snr_db"], 25.0)
                self.assertLess(spec["doppler"]["dominant_snr_db"], 10.0)

                probe = {
                    "status": "OK",
                    "rate_hz": 48000,
                    "clean_sigint_exit": True,
                    "non_zero_frames": len(samples),
                    "spectrum": spec,
                }
                gates = acoustic_probe.evaluate_graduation_gates([], active_probe=probe)
                self.assertEqual(gates["gate_2_signal_and_doppler"]["status"], "FAIL")

    def test_short_cw_captures_mark_doppler_unresolved_and_fail_gate2(self):
        for rate in (48000, 96000):
            cases = (
                (0.30, 0.0, False),
                (0.55, 0.25, True),
            )
            for duration_s, preroll_s, isolate in cases:
                for sigma in (0.0, 0.01):
                    samples = self._make_cw_samples(
                        sample_rate=rate,
                        duration_s=duration_s,
                        preroll_s=preroll_s,
                        sigma=sigma,
                        seed=970 + rate // 1000 + int(preroll_s * 100) + int(sigma * 100),
                    )
                    spec = acoustic_probe.analyze_spectrum(
                        samples,
                        sample_rate=rate,
                        carrier_hz=19000.0,
                        isolate_steady_state=isolate,
                    )
                    self.assertIsNotNone(spec)
                    self.assertAlmostEqual(spec["carrier_peak_hz"], 19000.0, delta=10.0)
                    self.assertGreater(spec["snr_db"], 20.0)
                    self.assertFalse(spec["doppler_resolved"])
                    self.assertGreaterEqual(
                        acoustic_probe.BLACKMAN_HARRIS_MAINLOBE_HALF_BINS
                        * spec["bin_width_hz"],
                        20.0,
                    )
                    dop = spec["doppler"]
                    self.assertIsNone(dop["dominant_shift_hz"])
                    self.assertIsNone(dop["dominant_snr_db"])
                    self.assertIsNone(dop["asymmetry_db"])
                    for side in ("lower", "upper"):
                        self.assertIsNone(dop[side]["peak_hz"])
                        self.assertIsNone(dop[side]["shift_hz"])
                        self.assertIsNone(dop[side]["peak_snr_db"])

                    probe = {
                        "status": "OK",
                        "rate_hz": rate,
                        "clean_sigint_exit": True,
                        "non_zero_frames": len(samples),
                        "spectrum": spec,
                    }
                    gates = acoustic_probe.evaluate_graduation_gates(
                        [], active_probe=probe
                    )
                    self.assertEqual(
                        gates["gate_2_signal_and_doppler"]["status"], "FAIL"
                    )

    def test_cw_captures_at_or_above_fft_resolution_threshold_preserve_doppler_gating(self):
        for rate, expected_fft in ((48000, 16384), (96000, 32768)):
            min_resolved_s = expected_fft / float(rate)

            stat_samples = self._make_cw_samples(
                sample_rate=rate,
                duration_s=min_resolved_s,
                sigma=0.01,
                seed=980 + rate // 1000,
            )
            stat_spec = acoustic_probe.analyze_spectrum(
                stat_samples,
                sample_rate=rate,
                carrier_hz=19000.0,
            )
            self.assertIsNotNone(stat_spec)
            self.assertEqual(stat_spec["fft_size"], expected_fft)
            self.assertTrue(stat_spec["doppler_resolved"])
            self.assertIsNotNone(stat_spec["doppler"]["dominant_snr_db"])
            self.assertLess(stat_spec["doppler"]["dominant_snr_db"], 10.0)
            stat_probe = {
                "status": "OK",
                "rate_hz": rate,
                "clean_sigint_exit": True,
                "non_zero_frames": len(stat_samples),
                "spectrum": stat_spec,
            }
            stat_gates = acoustic_probe.evaluate_graduation_gates(
                [], active_probe=stat_probe
            )
            self.assertEqual(
                stat_gates["gate_2_signal_and_doppler"]["status"], "FAIL"
            )

            mov_samples = self._make_cw_samples(
                sample_rate=rate,
                duration_s=min_resolved_s,
                doppler_hz=75.0,
                doppler_amp=0.1,
                sigma=0.01,
                seed=990 + rate // 1000,
            )
            mov_spec = acoustic_probe.analyze_spectrum(
                mov_samples,
                sample_rate=rate,
                carrier_hz=19000.0,
            )
            self.assertIsNotNone(mov_spec)
            self.assertEqual(mov_spec["fft_size"], expected_fft)
            self.assertTrue(mov_spec["doppler_resolved"])
            self.assertIsNotNone(mov_spec["doppler"]["dominant_snr_db"])
            self.assertGreaterEqual(mov_spec["doppler"]["dominant_snr_db"], 10.0)
            mov_probe = {
                "status": "OK",
                "rate_hz": rate,
                "clean_sigint_exit": True,
                "non_zero_frames": len(mov_samples),
                "spectrum": mov_spec,
            }
            mov_gates = acoustic_probe.evaluate_graduation_gates(
                [], active_probe=mov_probe
            )
            self.assertEqual(
                mov_gates["gate_2_signal_and_doppler"]["status"], "PASS"
            )

    def test_evaluate_graduation_gates_enforces_cw_fft_resolution_and_compat(self):
        def _probe(spectrum):
            return {
                "status": "OK",
                "rate_hz": 48000,
                "clean_sigint_exit": True,
                "non_zero_frames": 48000,
                "spectrum": spectrum,
            }

        # Explicit doppler_resolved=False must fail even with high SNR numbers
        gates_flag = acoustic_probe.evaluate_graduation_gates(
            [
                _probe(
                    {
                        "analysis_mode": acoustic_probe.ANALYSIS_MODE_CW_DOPPLER,
                        "doppler_resolved": False,
                        "snr_db": 40.0,
                        "doppler": {"dominant_snr_db": 30.0},
                    }
                )
            ]
        )
        self.assertEqual(gates_flag["gate_2_signal_and_doppler"]["status"], "FAIL")

        # Insufficient bin_width_hz against default doppler_min_hz (20.0 Hz) must fail
        gates_df = acoustic_probe.evaluate_graduation_gates(
            [
                _probe(
                    {
                        "analysis_mode": acoustic_probe.ANALYSIS_MODE_CW_DOPPLER,
                        "bin_width_hz": 5.859,
                        "snr_db": 40.0,
                        "doppler": {"dominant_snr_db": 30.0},
                    }
                )
            ]
        )
        self.assertEqual(gates_df["gate_2_signal_and_doppler"]["status"], "FAIL")

        # Insufficient bin_width_hz against custom doppler_band_hz[0] must fail
        gates_custom_band = acoustic_probe.evaluate_graduation_gates(
            [
                _probe(
                    {
                        "analysis_mode": acoustic_probe.ANALYSIS_MODE_CW_DOPPLER,
                        "bin_width_hz": 2.93,
                        "doppler_band_hz": [10.0, 200.0],
                        "snr_db": 40.0,
                        "doppler": {"dominant_snr_db": 30.0},
                    }
                )
            ]
        )
        self.assertEqual(
            gates_custom_band["gate_2_signal_and_doppler"]["status"], "FAIL"
        )

        # Resolved bin_width_hz passes
        gates_resolved = acoustic_probe.evaluate_graduation_gates(
            [
                _probe(
                    {
                        "analysis_mode": acoustic_probe.ANALYSIS_MODE_CW_DOPPLER,
                        "bin_width_hz": 2.93,
                        "doppler_band_hz": [20.0, 200.0],
                        "doppler_resolved": True,
                        "snr_db": 40.0,
                        "doppler": {"dominant_snr_db": 30.0},
                    }
                )
            ]
        )
        self.assertEqual(gates_resolved["gate_2_signal_and_doppler"]["status"], "PASS")

        # Minimal synthetic dict omitting doppler_resolved and bin_width_hz remains compatible
        gates_minimal = acoustic_probe.evaluate_graduation_gates(
            [
                _probe(
                    {
                        "analysis_mode": acoustic_probe.ANALYSIS_MODE_CW_DOPPLER,
                        "snr_db": 25.0,
                        "doppler": {"dominant_snr_db": 20.0},
                    }
                )
            ]
        )
        self.assertEqual(gates_minimal["gate_2_signal_and_doppler"]["status"], "PASS")


class TestAcousticProbeWavValidationAndNullSpectrum(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_probe_wav_test_")
        self.lock_path = os.path.join(self.tmpdir, "alsa_pcm0c8.lock")
        self.out_path = os.path.join(self.tmpdir, "lab_acoustic.json")
        acoustic_probe.reset_stop_flag()

    def tearDown(self):
        acoustic_probe.reset_stop_flag()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_stub_tinycap(
        self,
        name,
        force_rate=None,
        force_channels=None,
        n_frames=None,
        fallback_96k_to_48k=False,
    ):
        script = (
            "#!/usr/bin/env python3\n"
            "import math, random, signal, struct, sys, time, wave\n"
            "args = sys.argv[1:]\n"
            "out = args[0]\n"
            "req_rate = int(args[args.index('-r') + 1])\n"
            "req_ch = int(args[args.index('-c') + 1])\n"
            f"force_rate = {force_rate!r}\n"
            f"force_channels = {force_channels!r}\n"
            f"fixed_frames = {n_frames!r}\n"
            f"fallback_96k = {fallback_96k_to_48k!r}\n"
            "actual_rate = force_rate if force_rate is not None else req_rate\n"
            "if fallback_96k and req_rate == 96000:\n"
            "    actual_rate = 48000\n"
            "actual_ch = force_channels if force_channels is not None else req_ch\n"
            "running = True\n"
            "def on_int(s, f):\n"
            "    global running\n"
            "    running = False\n"
            "signal.signal(signal.SIGINT, on_int)\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(actual_ch)\n"
            "    wf.setsampwidth(2)\n"
            "    wf.setframerate(actual_rate)\n"
            "    wf.writeframes(b'')\n"
            "while running:\n"
            "    time.sleep(0.01)\n"
            "n = fixed_frames if fixed_frames is not None else int(actual_rate * 0.25)\n"
            "rng = random.Random(11)\n"
            "buf = []\n"
            "for i in range(n):\n"
            "    t = i / float(actual_rate)\n"
            "    v = 0.35 * math.sin(2.0 * math.pi * 19000.0 * t) + rng.uniform(-0.01, 0.01)\n"
            "    s = int(max(-32767, min(32767, round(v * 32767))))\n"
            "    for _ in range(actual_ch):\n"
            "        buf.append(s)\n"
            "with wave.open(out, 'wb') as wf:\n"
            "    wf.setnchannels(actual_ch)\n"
            "    wf.setsampwidth(2)\n"
            "    wf.setframerate(actual_rate)\n"
            "    wf.writeframes(struct.pack('<%dh' % len(buf), *buf))\n"
            "sys.exit(0)\n"
        )
        return _write_executable(os.path.join(self.tmpdir, name), script)

    def _write_stub_tinyplay(self, name="stub_tinyplay.py"):
        return _write_executable(
            os.path.join(self.tmpdir, name),
            "#!/usr/bin/env python3\nimport time\ntime.sleep(5)\n",
        )

    def test_wav_sample_rate_fallback_fails_closed_and_fails_gate1(self):
        stub_cap = self._write_stub_tinycap("stub_cap_16k.py", force_rate=16000)
        probe = acoustic_probe.run_capture_probe(
            rate=48000,
            channels=1,
            window_s=0.1,
            carrier_hz=19000.0,
            tinycap_bin=stub_cap,
            alsa_lock=self.lock_path,
        )
        self.assertEqual(probe["status"], acoustic_probe.STANDBY_UNSUPPORTED_RATE)
        self.assertEqual(probe["rate_hz"], 48000)
        self.assertEqual(probe["captured_sample_rate_hz"], 16000)
        self.assertEqual(probe["captured_channels"], 1)
        self.assertIsNone(probe["spectrum"])
        self.assertIn("sample rate mismatch", probe["detail"])
        self.assertIn("48000", probe["detail"])
        self.assertIn("16000", probe["detail"])

        gates = acoustic_probe.evaluate_graduation_gates([probe])
        self.assertEqual(gates["gate_1_high_rate_capture"]["status"], "FAIL")
        self.assertEqual(gates["gate_2_signal_and_doppler"]["status"], "FAIL")

    def test_wav_channel_mismatch_fails_closed_and_fails_gate1(self):
        stub_cap = self._write_stub_tinycap("stub_cap_mono.py", force_channels=1)
        probe = acoustic_probe.run_capture_probe(
            rate=48000,
            channels=2,
            window_s=0.1,
            carrier_hz=19000.0,
            tinycap_bin=stub_cap,
            alsa_lock=self.lock_path,
        )
        self.assertEqual(probe["status"], acoustic_probe.STANDBY_UNSUPPORTED_RATE)
        self.assertEqual(probe["rate_hz"], 48000)
        self.assertEqual(probe["captured_sample_rate_hz"], 48000)
        self.assertEqual(probe["channels"], 2)
        self.assertEqual(probe["captured_channels"], 1)
        self.assertIsNone(probe["spectrum"])
        self.assertIn("channel mismatch", probe["detail"])

        gates = acoustic_probe.evaluate_graduation_gates([probe])
        self.assertEqual(gates["gate_1_high_rate_capture"]["status"], "FAIL")

    def test_null_cw_spectrum_fails_closed(self):
        # 32 non-zero frames at 48 kHz is too short for compute_psd() -> analyze_spectrum() returns None
        stub_cap = self._write_stub_tinycap("stub_cap_short_cw.py", n_frames=32)
        probe = acoustic_probe.run_capture_probe(
            rate=48000,
            channels=1,
            window_s=0.1,
            carrier_hz=19000.0,
            tinycap_bin=stub_cap,
            alsa_lock=self.lock_path,
        )
        self.assertEqual(probe["status"], acoustic_probe.STANDBY_UNSUPPORTED_RATE)
        self.assertEqual(probe["captured_sample_rate_hz"], 48000)
        self.assertEqual(probe["captured_channels"], 1)
        self.assertIsNone(probe["spectrum"])
        self.assertIn("unable to compute spectrum", probe["detail"])

        gates = acoustic_probe.evaluate_graduation_gates([probe])
        self.assertEqual(gates["gate_1_high_rate_capture"]["status"], "FAIL")

    def test_null_fmcw_spectrum_fails_closed(self):
        # 1000 non-zero frames at 48 kHz is shorter than one 50 ms FMCW sweep (2400 frames) -> analyze_fmcw() returns None
        stub_cap = self._write_stub_tinycap("stub_cap_short_fmcw.py", n_frames=1000)
        stub_play = self._write_stub_tinyplay()
        probe = acoustic_probe.run_capture_probe(
            rate=48000,
            channels=1,
            window_s=0.1,
            carrier_hz=19000.0,
            chirp_end_hz=21000.0,
            active_mode=True,
            stimulus_waveform="fmcw",
            tinycap_bin=stub_cap,
            tinyplay_bin=stub_play,
            alsa_lock=self.lock_path,
        )
        self.assertEqual(probe["status"], acoustic_probe.STANDBY_UNSUPPORTED_RATE)
        self.assertEqual(probe["captured_sample_rate_hz"], 48000)
        self.assertEqual(probe["captured_channels"], 1)
        self.assertIsNone(probe["spectrum"])
        self.assertIn("unable to compute FMCW spectrum", probe["detail"])

    def test_evaluate_graduation_gates_rejects_mismatched_captured_rate_and_channels(self):
        cw_spec = {
            "analysis_mode": acoustic_probe.ANALYSIS_MODE_CW_DOPPLER,
            "snr_db": 30.0,
            "doppler": {"dominant_snr_db": 22.0},
        }
        fmcw_spec = {
            "analysis_mode": acoustic_probe.ANALYSIS_MODE_FMCW_DECHIRP,
            "sweeps_analyzed": 4,
            "beat_snr_db": 25.0,
            "motion_contrast_db": 18.0,
        }

        # Mismatched captured_sample_rate_hz (16 kHz when 48 kHz requested) fails Gate 1 and Gate 2
        rate_mismatch_cw = {
            "status": "OK",
            "rate_hz": 48000,
            "captured_sample_rate_hz": 16000,
            "channels": 1,
            "captured_channels": 1,
            "clean_sigint_exit": True,
            "non_zero_frames": 16000,
            "spectrum": cw_spec,
        }
        gates_cw = acoustic_probe.evaluate_graduation_gates([rate_mismatch_cw])
        self.assertEqual(gates_cw["gate_1_high_rate_capture"]["status"], "FAIL")
        self.assertEqual(gates_cw["gate_2_signal_and_doppler"]["status"], "FAIL")

        # Even if captured rate is 48 kHz, mismatching requested 96 kHz fails Gate 1 and Gate 2
        rate_mismatch_fmcw = {
            "status": "OK",
            "rate_hz": 96000,
            "captured_sample_rate_hz": 48000,
            "channels": 1,
            "captured_channels": 1,
            "clean_sigint_exit": True,
            "non_zero_frames": 48000,
            "spectrum": fmcw_spec,
        }
        gates_fmcw = acoustic_probe.evaluate_graduation_gates(
            [], active_probe=rate_mismatch_fmcw
        )
        self.assertEqual(gates_fmcw["gate_1_high_rate_capture"]["status"], "FAIL")
        self.assertEqual(gates_fmcw["gate_2_signal_and_doppler"]["status"], "FAIL")

        # Mismatched captured_channels fails Gate 1 and Gate 2
        channel_mismatch = {
            "status": "OK",
            "rate_hz": 48000,
            "captured_sample_rate_hz": 48000,
            "channels": 2,
            "captured_channels": 1,
            "clean_sigint_exit": True,
            "non_zero_frames": 48000,
            "spectrum": cw_spec,
        }
        gates_ch = acoustic_probe.evaluate_graduation_gates([channel_mismatch])
        self.assertEqual(gates_ch["gate_1_high_rate_capture"]["status"], "FAIL")
        self.assertEqual(gates_ch["gate_2_signal_and_doppler"]["status"], "FAIL")

        # Matching captured_sample_rate_hz and captured_channels pass both gates
        matching = {
            "status": "OK",
            "rate_hz": 48000,
            "captured_sample_rate_hz": 48000,
            "channels": 1,
            "captured_channels": 1,
            "clean_sigint_exit": True,
            "non_zero_frames": 48000,
            "spectrum": cw_spec,
        }
        gates_ok = acoustic_probe.evaluate_graduation_gates([matching])
        self.assertEqual(gates_ok["gate_1_high_rate_capture"]["status"], "PASS")
        self.assertEqual(gates_ok["gate_2_signal_and_doppler"]["status"], "PASS")

    def test_run_probe_suite_skips_fallback_96khz_and_selects_verified_48khz_active_rate(self):
        stub_cap = self._write_stub_tinycap(
            "stub_cap_fallback_96k.py", fallback_96k_to_48k=True
        )
        stub_play = self._write_stub_tinyplay()

        res = acoustic_probe.run_probe_suite(
            rates=(48000, 96000),
            channels=(1,),
            window_s=0.1,
            carrier_hz=19000.0,
            active_mode=True,
            stimulus_waveform="sine",
            tinycap_bin=stub_cap,
            tinyplay_bin=stub_play,
            alsa_lock=self.lock_path,
            out_path=self.out_path,
        )

        self.assertEqual(res["status"], "OK")
        self.assertEqual(len(res["probes"]), 2)
        p48, p96 = res["probes"]
        self.assertEqual(p48["rate_hz"], 48000)
        self.assertEqual(p48["captured_sample_rate_hz"], 48000)
        self.assertEqual(p48["captured_channels"], 1)
        self.assertEqual(p48["status"], "OK")
        self.assertIsNotNone(p48["spectrum"])

        self.assertEqual(p96["rate_hz"], 96000)
        self.assertEqual(p96["captured_sample_rate_hz"], 48000)
        self.assertEqual(p96["captured_channels"], 1)
        self.assertEqual(p96["status"], acoustic_probe.STANDBY_UNSUPPORTED_RATE)
        self.assertIsNone(p96["spectrum"])

        self.assertIsNotNone(res["active_probe"])
        self.assertEqual(res["active_probe"]["rate_hz"], 48000)
        self.assertEqual(res["active_probe"]["captured_sample_rate_hz"], 48000)
        self.assertEqual(res["active_probe"]["status"], "OK")
        self.assertEqual(
            res["graduation_gates"]["gate_1_high_rate_capture"]["status"], "PASS"
        )

    def test_stop_signal_standby_entry_initializes_captured_fields_to_none(self):
        acoustic_probe._STOP_REQUESTED = True
        res = acoustic_probe.run_probe_suite(
            rates=(48000,),
            channels=(1,),
            window_s=0.1,
            tinycap_bin=os.path.join(self.tmpdir, "unused"),
            alsa_lock=self.lock_path,
            out_path=self.out_path,
        )
        self.assertEqual(res["status"], acoustic_probe.STANDBY_ALSA_BUSY)
        self.assertEqual(len(res["probes"]), 1)
        self.assertIn("captured_sample_rate_hz", res["probes"][0])
        self.assertIn("captured_channels", res["probes"][0])
        self.assertIsNone(res["probes"][0]["captured_sample_rate_hz"])
        self.assertIsNone(res["probes"][0]["captured_channels"])

    def test_active_mode_fast_exiting_tinycap_returns_standby_not_ok(self):
        play_sentinel = os.path.join(self.tmpdir, "tinyplay_ran.sentinel")
        pregen_wav = _make_synthetic_wav(
            os.path.join(self.tmpdir, "pregen_fast.wav"),
            sample_rate=48000,
            duration_s=0.1,
            channels=1,
            tones=((19000.0, 0.4),),
        )
        fast_cap = _write_executable(
            os.path.join(self.tmpdir, "stub_cap_fast_exit_0.py"),
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            f"os.replace({pregen_wav!r}, sys.argv[1])\n"
            "os._exit(0)\n",
        )
        tracking_play = _write_executable(
            os.path.join(self.tmpdir, "stub_play_tracking.py"),
            "#!/usr/bin/env python3\n"
            "import sys\n"
            f"with open({play_sentinel!r}, 'w') as fh:\n"
            "    fh.write('ran')\n"
            "sys.exit(0)\n",
        )

        from unittest import mock

        orig_wait = acoustic_probe._wait_capture_ready

        def _wait_after_fast_exit(proc, cap_wav, *args, **kwargs):
            proc.wait(timeout=5.0)
            return orig_wait(proc, cap_wav, *args, **kwargs)

        with mock.patch.object(
            acoustic_probe, "_wait_capture_ready", side_effect=_wait_after_fast_exit
        ):
            probe = acoustic_probe.run_capture_probe(
                rate=48000,
                channels=1,
                window_s=0.2,
                carrier_hz=19000.0,
                active_mode=True,
                tinycap_bin=fast_cap,
                tinyplay_bin=tracking_play,
                alsa_lock=self.lock_path,
            )
        self.assertEqual(probe["status"], acoustic_probe.STANDBY_UNSUPPORTED_RATE)
        self.assertIsNone(probe["play_returncode"])
        self.assertIsNone(probe["spectrum"])
        self.assertFalse(os.path.exists(play_sentinel))
        self.assertIn("tinyplay did not start", probe.get("detail", ""))

    def test_mono_request_with_stereo_wav_returns_standby_unsupported_rate(self):
        stub_cap = self._write_stub_tinycap("stub_cap_stereo.py", force_channels=2)
        probe = acoustic_probe.run_capture_probe(
            rate=48000,
            channels=1,
            window_s=0.1,
            carrier_hz=19000.0,
            tinycap_bin=stub_cap,
            alsa_lock=self.lock_path,
        )
        self.assertEqual(probe["status"], acoustic_probe.STANDBY_UNSUPPORTED_RATE)
        self.assertEqual(probe["channels"], 1)
        self.assertEqual(probe["captured_channels"], 2)
        self.assertIsNone(probe["spectrum"])
        self.assertIn("channel mismatch", probe.get("detail", ""))


class TestNoiseFloorGuardsAndFailClosedGates(unittest.TestCase):
    def test_analyze_spectrum_rejects_64_sample_96khz_gaussian_noise(self):
        rng = random.Random(42)
        samples = [rng.gauss(0.0, 0.05) for _ in range(64)]
        self.assertIsNone(
            acoustic_probe.analyze_spectrum(samples, 96000, carrier_hz=19000.0)
        )

    def test_analyze_spectrum_rejects_inverted_and_invalid_noise_bounds(self):
        rng = random.Random(101)
        fs = 48000
        samples = [rng.gauss(0.0, 0.05) for _ in range(16384)]

        # Inverted bounds (250.0, 200.0) and other invalid bounds must return None
        for inner, outer in (
            (250.0, 200.0),
            (250.0, 250.0),
            (0.0, 1000.0),
            (-100.0, 1000.0),
            (float("nan"), 1000.0),
            (250.0, float("inf")),
            (250.0, float("nan")),
            ("bad", 1000.0),
        ):
            self.assertIsNone(
                acoustic_probe.analyze_spectrum(
                    samples,
                    fs,
                    carrier_hz=19000.0,
                    noise_inner_hz=inner,
                    noise_outer_hz=outer,
                ),
                "Expected None for invalid noise bounds (%r, %r)" % (inner, outer),
            )

        # Narrow band spanning fewer than MIN_NOISE_BINS FFT bins (n=1024 -> df=46.875 Hz, width=20 Hz -> <=2 bins)
        short_samples = [
            0.4 * math.sin(2.0 * math.pi * 19000.0 * i / fs) + rng.gauss(0.0, 0.005)
            for i in range(1024)
        ]
        self.assertIsNone(
            acoustic_probe.analyze_spectrum(
                short_samples,
                fs,
                carrier_hz=19000.0,
                noise_inner_hz=250.0,
                noise_outer_hz=270.0,
            )
        )

    def test_analyze_spectrum_mainlobe_clearance_boundaries(self):
        rng = random.Random(17)
        fs = 48000

        def _tone(n):
            return [
                0.4 * math.sin(2.0 * math.pi * 19000.0 * i / fs) + rng.gauss(0.0, 0.005)
                for i in range(n)
            ]

        # 512 samples -> df=93.75 Hz, mainlobe_half_bw_hz=375.0 Hz >= 250.0 -> rejected
        self.assertIsNone(
            acoustic_probe.analyze_spectrum(_tone(512), fs, carrier_hz=19000.0)
        )
        # 1024 samples -> df=46.875 Hz, mainlobe_half_bw_hz=187.5 Hz < 250.0 -> accepted
        spec = acoustic_probe.analyze_spectrum(_tone(1024), fs, carrier_hz=19000.0)
        self.assertIsNotNone(spec)
        self.assertGreater(spec["snr_db"], 20.0)
        # Exact equality boundary (mainlobe_half_bw_hz == noise_inner_hz == 187.5 Hz) -> rejected
        self.assertIsNone(
            acoustic_probe.analyze_spectrum(
                _tone(1024),
                fs,
                carrier_hz=19000.0,
                noise_inner_hz=187.5,
                noise_outer_hz=1000.0,
            )
        )

    def test_evaluate_graduation_gates_rejects_non_finite_cw_and_fmcw_metrics(self):
        def _cw_probe(**spec_overrides):
            spec = {
                "analysis_mode": acoustic_probe.ANALYSIS_MODE_CW_DOPPLER,
                "bin_width_hz": 2.93,
                "doppler_band_hz": [20.0, 200.0],
                "doppler_resolved": True,
                "snr_db": 30.0,
                "doppler": {"dominant_snr_db": 22.0},
            }
            spec.update(spec_overrides)
            return {
                "status": "OK",
                "rate_hz": 48000,
                "captured_sample_rate_hz": 48000,
                "channels": 1,
                "captured_channels": 1,
                "clean_sigint_exit": True,
                "non_zero_frames": 48000,
                "spectrum": spec,
            }

        def _fmcw_probe(**spec_overrides):
            spec = {
                "analysis_mode": acoustic_probe.ANALYSIS_MODE_FMCW_DECHIRP,
                "chirp_synced": True,
                "sync_peak_ratio": 12.0,
                "sweeps_analyzed": 4,
                "beat_snr_db": 25.0,
                "motion_contrast_db": 18.0,
            }
            spec.update(spec_overrides)
            return {
                "status": "OK",
                "rate_hz": 48000,
                "captured_sample_rate_hz": 48000,
                "channels": 1,
                "captured_channels": 1,
                "clean_sigint_exit": True,
                "non_zero_frames": 48000,
                "spectrum": spec,
            }

        # Sanity: valid CW and FMCW probes pass Gate 2
        self.assertEqual(
            acoustic_probe.evaluate_graduation_gates([_cw_probe()])[
                "gate_2_signal_and_doppler"
            ]["status"],
            "PASS",
        )
        self.assertEqual(
            acoustic_probe.evaluate_graduation_gates([_fmcw_probe()])[
                "gate_2_signal_and_doppler"
            ]["status"],
            "PASS",
        )

        bad_values = (float("nan"), float("inf"), float("-inf"), "bad", True)

        # CW malformed metrics must all FAIL Gate 2
        for bad in bad_values:
            for label, probe in (
                ("bin_width_hz", _cw_probe(bin_width_hz=bad)),
                ("doppler_min_hz", _cw_probe(doppler_band_hz=[bad, 200.0])),
                ("snr_db", _cw_probe(snr_db=bad)),
                ("dominant_snr_db", _cw_probe(doppler={"dominant_snr_db": bad})),
            ):
                gates = acoustic_probe.evaluate_graduation_gates([probe])
                self.assertEqual(
                    gates["gate_2_signal_and_doppler"]["status"],
                    "FAIL",
                    "CW Gate 2 must FAIL for %s=%r" % (label, bad),
                )

        # FMCW malformed metrics must all FAIL Gate 2
        for bad in bad_values:
            for label, probe in (
                ("beat_snr_db", _fmcw_probe(beat_snr_db=bad)),
                ("motion_contrast_db", _fmcw_probe(motion_contrast_db=bad)),
                ("sync_peak_ratio", _fmcw_probe(sync_peak_ratio=bad)),
                ("sweeps_analyzed", _fmcw_probe(sweeps_analyzed=bad)),
            ):
                gates = acoustic_probe.evaluate_graduation_gates([probe])
                self.assertEqual(
                    gates["gate_2_signal_and_doppler"]["status"],
                    "FAIL",
                    "FMCW Gate 2 must FAIL for %s=%r" % (label, bad),
                )

        # Malformed min_snr_db must FAIL Gate 2 even for valid probes
        for bad in bad_values:
            gates_cw = acoustic_probe.evaluate_graduation_gates(
                [_cw_probe()], min_snr_db=bad
            )
            self.assertEqual(
                gates_cw["gate_2_signal_and_doppler"]["status"],
                "FAIL",
                "CW Gate 2 must FAIL for min_snr_db=%r" % (bad,),
            )
            gates_fmcw = acoustic_probe.evaluate_graduation_gates(
                [_fmcw_probe()], min_snr_db=bad
            )
            self.assertEqual(
                gates_fmcw["gate_2_signal_and_doppler"]["status"],
                "FAIL",
                "FMCW Gate 2 must FAIL for min_snr_db=%r" % (bad,),
            )

    def test_evaluate_graduation_gates_rejects_booleans_and_nonfinite_capture_fields(
        self,
    ):
        def _valid_probe(**overrides):
            probe = {
                "status": "OK",
                "rate_hz": 48000,
                "captured_sample_rate_hz": 48000,
                "channels": 1,
                "captured_channels": 1,
                "clean_sigint_exit": True,
                "non_zero_frames": 48000,
                "spectrum": {
                    "analysis_mode": acoustic_probe.ANALYSIS_MODE_CW_DOPPLER,
                    "bin_width_hz": 2.93,
                    "doppler_band_hz": [20.0, 200.0],
                    "doppler_resolved": True,
                    "snr_db": 30.0,
                    "doppler": {"dominant_snr_db": 22.0},
                },
            }
            probe.update(overrides)
            return probe

        # Baseline valid probe passes both Gate 1 and Gate 2
        baseline = acoustic_probe.evaluate_graduation_gates([_valid_probe()])
        self.assertEqual(baseline["gate_1_high_rate_capture"]["status"], "PASS")
        self.assertEqual(baseline["gate_2_signal_and_doppler"]["status"], "PASS")
        self.assertFalse(baseline["ready_for_production_graduation"])

        # Integer-valued float sample rate remains backward-compatible
        float_rate = acoustic_probe.evaluate_graduation_gates(
            [_valid_probe(rate_hz=48000.0, captured_sample_rate_hz=48000.0)]
        )
        self.assertEqual(float_rate["gate_1_high_rate_capture"]["status"], "PASS")
        self.assertEqual(float_rate["gate_2_signal_and_doppler"]["status"], "PASS")

        # Malformed capture format and frame counts must FAIL both Gate 1 and Gate 2
        # without raising OverflowError
        bad_cases = (
            {"captured_channels": True},
            {"channels": True},
            {"non_zero_frames": True},
            {"non_zero_frames": False},
            {"non_zero_frames": float("inf")},
            {"non_zero_frames": float("-inf")},
            {"non_zero_frames": float("nan")},
            {"non_zero_frames": 1.5},
            {"captured_sample_rate_hz": float("inf")},
            {"captured_sample_rate_hz": float("-inf")},
            {"captured_sample_rate_hz": float("nan")},
            {"rate_hz": float("inf")},
            {"rate_hz": float("nan")},
            {"rate_hz": float("inf"), "captured_sample_rate_hz": None},
            {"rate_hz": 48000.5, "captured_sample_rate_hz": 48000.5},
        )
        for overrides in bad_cases:
            probe = _valid_probe(**overrides)
            gates = acoustic_probe.evaluate_graduation_gates([probe])
            self.assertEqual(
                gates["gate_1_high_rate_capture"]["status"],
                "FAIL",
                "Gate 1 must FAIL for %r" % (overrides,),
            )
            self.assertEqual(
                gates["gate_2_signal_and_doppler"]["status"],
                "FAIL",
                "Gate 2 must FAIL for %r" % (overrides,),
            )
            self.assertFalse(gates["ready_for_production_graduation"])

        # Direct _probe_capture_format_matches checks for inf/nan/bool without OverflowError
        for overrides in (
            {"captured_sample_rate_hz": float("inf")},
            {"captured_sample_rate_hz": float("nan")},
            {"rate_hz": float("inf")},
            {"rate_hz": float("nan")},
            {"captured_channels": True},
            {"channels": True},
        ):
            self.assertFalse(
                acoustic_probe._probe_capture_format_matches(_valid_probe(**overrides)),
                "_probe_capture_format_matches must return False for %r"
                % (overrides,),
            )

        # _finite_float aligns with shared deck.lab.gates.as_finite_number
        self.assertEqual(acoustic_probe._finite_float(12.5), 12.5)
        for bad in (True, False, None, "12.5", float("inf"), float("nan"), 10**400):
            self.assertIsNone(
                acoustic_probe._finite_float(bad),
                "_finite_float must reject %r" % (bad,),
            )

    def test_analyze_fmcw_1_5_sweep_fallback_clears_sync_state(self):
        from unittest import mock

        fs = 48000
        sweep_s = 0.1
        sweep_frames = int(round(fs * sweep_s))  # 4800
        f0 = 19000.0
        f1 = 21000.0
        bw = f1 - f0
        k_slope = bw / (sweep_frames / float(fs))

        # Construct a 1.5-sweep capture (7200 samples) where the chirp begins at offset 3000,
        # leaving only 4200 < 4800 samples after sync_offset -> available_sweeps == 0 -> fallback to 0.
        chirp = [
            0.5
            * math.sin(
                2.0
                * math.pi
                * (f0 * (i / float(fs)) + 0.5 * k_slope * (i / float(fs)) ** 2)
            )
            for i in range(sweep_frames)
        ]
        n_total = int(1.5 * sweep_frames)  # 7200
        samples = [0.0] * 3000 + chirp[: n_total - 3000]
        self.assertEqual(len(samples), 7200)

        # Verify both natural sync detection and explicit sync_offset=3000 fallback
        with mock.patch.object(
            acoustic_probe,
            "_find_chirp_sync_offset",
            return_value=(3000, 14.5),
        ):
            res = acoustic_probe.analyze_fmcw(
                samples,
                fs,
                freq_start_hz=f0,
                freq_end_hz=f1,
                sweep_s=sweep_s,
            )
        self.assertIsNotNone(res)
        self.assertEqual(res["sync_offset_samples"], 0)
        self.assertFalse(res["chirp_synced"])
        self.assertEqual(res["sync_peak_ratio"], 0.0)

        # Also verify unmocked 1.5-sweep shifted capture never reports chirp_synced=True with sync_offset_samples=0
        res_unmocked = acoustic_probe.analyze_fmcw(
            samples,
            fs,
            freq_start_hz=f0,
            freq_end_hz=f1,
            sweep_s=sweep_s,
        )
        self.assertIsNotNone(res_unmocked)
        self.assertEqual(res_unmocked["sync_offset_samples"], 0)
        self.assertFalse(res_unmocked["chirp_synced"])
        self.assertEqual(res_unmocked["sync_peak_ratio"], 0.0)

    def test_shared_noise_floor_helper_used_by_cw_and_hf_sweep(self):
        from unittest import mock

        if REPO_ROOT not in sys.path:
            sys.path.insert(0, REPO_ROOT)
        from deck.lab import acoustic_probe as pkg_acoustic_probe
        from deck.lab.ultrasonic_modem import hf_sweep

        self.assertEqual(acoustic_probe.MIN_NOISE_BINS, 4)
        self.assertEqual(hf_sweep.MIN_NOISE_BINS, 4)

        rng = random.Random(7)
        fs = 48000
        samples = [
            0.4 * math.sin(2.0 * math.pi * 19000.0 * i / fs) + rng.gauss(0.0, 0.005)
            for i in range(2048)
        ]

        with mock.patch.object(
            acoustic_probe,
            "compute_adjacent_noise_floor",
            wraps=acoustic_probe.compute_adjacent_noise_floor,
        ) as spy_cw:
            cw_res = acoustic_probe.analyze_spectrum(samples, fs, carrier_hz=19000.0)
            self.assertIsNotNone(cw_res)
            self.assertEqual(spy_cw.call_count, 1)

        with mock.patch.object(
            pkg_acoustic_probe,
            "compute_adjacent_noise_floor",
            wraps=pkg_acoustic_probe.compute_adjacent_noise_floor,
        ) as spy_hf:
            hf_res = hf_sweep.analyze_tone_response(samples, fs, 19000.0)
            self.assertIsNotNone(hf_res)
            self.assertEqual(spy_hf.call_count, 1)


class TestGuardedWavIO(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="test_acoustic_wav_io_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_read_wav_pcm16_rejects_fifo_dir_device_symlink_and_oversized(self):
        import errno
        from unittest import mock

        valid_wav = os.path.join(self.tmpdir, "valid.wav")
        acoustic_probe.generate_stimulus_wav(
            valid_wav,
            sample_rate=48000,
            duration_s=0.05,
            waveform="sine",
            freq_start_hz=19000.0,
        )

        # FIFO fails fast without blocking
        fifo_path = os.path.join(self.tmpdir, "input.fifo")
        os.mkfifo(fifo_path)
        t0 = time.monotonic()
        with self.assertRaises(OSError):
            acoustic_probe.read_wav_pcm16(fifo_path)
        self.assertLess(time.monotonic() - t0, 1.0)

        # Directory and device node fail fast
        subdir = os.path.join(self.tmpdir, "not_a_wav_dir")
        os.mkdir(subdir)
        with self.assertRaises(OSError) as ctx_dir:
            acoustic_probe.read_wav_pcm16(subdir)
        self.assertEqual(ctx_dir.exception.errno, errno.EISDIR)

        if os.path.exists("/dev/null"):
            with self.assertRaises(OSError):
                acoustic_probe.read_wav_pcm16("/dev/null")

        # Symlink leaf and symlink parent directory fail with ELOOP
        sym_wav = os.path.join(self.tmpdir, "sym.wav")
        os.symlink(valid_wav, sym_wav)
        with self.assertRaises(OSError) as ctx_sym:
            acoustic_probe.read_wav_pcm16(sym_wav)
        self.assertEqual(ctx_sym.exception.errno, errno.ELOOP)

        real_dir = os.path.join(self.tmpdir, "real_wav_dir")
        os.mkdir(real_dir)
        nested_wav = os.path.join(real_dir, "nested.wav")
        acoustic_probe.generate_stimulus_wav(nested_wav, sample_rate=48000, duration_s=0.02)
        sym_dir = os.path.join(self.tmpdir, "sym_wav_dir")
        os.symlink(real_dir, sym_dir)
        with self.assertRaises(OSError) as ctx_pdir:
            acoustic_probe.read_wav_pcm16(os.path.join(sym_dir, "nested.wav"))
        self.assertEqual(ctx_pdir.exception.errno, errno.ELOOP)

        # Oversized WAV by max_bytes or max_frames fails BEFORE struct.unpack is called
        file_size = os.path.getsize(valid_wav)
        with mock.patch.object(
            acoustic_probe.struct,
            "unpack",
            side_effect=AssertionError("struct.unpack must not be called on oversized WAV"),
        ):
            with self.assertRaises(ValueError):
                acoustic_probe.read_wav_pcm16(valid_wav, max_bytes=file_size - 1)
            with self.assertRaises(ValueError):
                acoustic_probe.read_wav_pcm16(valid_wav, max_frames=100)

        # read_and_validate_wav_pcm16 surfaces rejected WAV errors cleanly without mock audio
        for bad_path in (fifo_path, sym_wav, subdir):
            pcm, err = acoustic_probe.read_and_validate_wav_pcm16(
                bad_path, expected_rate=48000, expected_channels=1
            )
            self.assertIsNone(pcm)
            self.assertIsNotNone(err)
            self.assertIn("invalid wav output", err)

        pcm_over, err_over = acoustic_probe.read_and_validate_wav_pcm16(
            valid_wav, expected_rate=48000, expected_channels=1, max_frames=100
        )
        self.assertIsNone(pcm_over)
        self.assertIsNotNone(err_over)
        self.assertIn("invalid wav output", err_over)

    def test_generate_stimulus_wav_refuses_symlinks_and_writes_atomically(self):
        import errno
        from unittest import mock

        victim = os.path.join(self.tmpdir, "victim.txt")
        with open(victim, "wb") as fh:
            fh.write(b"ORIGINAL-CONTENT")

        valid_link = os.path.join(self.tmpdir, "stim_link.wav")
        os.symlink(victim, valid_link)
        broken_target = os.path.join(self.tmpdir, "broken_target.wav")
        broken_link = os.path.join(self.tmpdir, "broken_stim_link.wav")
        os.symlink(broken_target, broken_link)

        for link_path in (valid_link, broken_link):
            with self.assertRaises(OSError) as ctx:
                acoustic_probe.generate_stimulus_wav(
                    link_path, sample_rate=48000, duration_s=0.02
                )
            self.assertEqual(ctx.exception.errno, errno.ELOOP)

        with open(victim, "rb") as fh:
            self.assertEqual(fh.read(), b"ORIGINAL-CONTENT")
        self.assertFalse(os.path.exists(broken_target))

        # Invalid numeric arguments fail before creating any file
        bad_wav = os.path.join(self.tmpdir, "bad_stim.wav")
        for kwargs in (
            {"duration_s": float("nan")},
            {"amplitude": True},
            {"sample_rate": False},
            {"waveform": "square"},
        ):
            with self.assertRaises(ValueError):
                acoustic_probe.generate_stimulus_wav(bad_wav, **kwargs)
            self.assertFalse(os.path.exists(bad_wav))

        # Atomic replace and temp-file cleanup on error
        out_dir = os.path.join(self.tmpdir, "atomic_stim")
        os.mkdir(out_dir)
        out_wav = os.path.join(out_dir, "stim.wav")
        real_replace = os.replace
        replace_calls = []

        def _spy_replace(src, dst):
            replace_calls.append((src, dst))
            real_replace(src, dst)

        with mock.patch("os.replace", side_effect=_spy_replace):
            acoustic_probe.generate_stimulus_wav(out_wav, sample_rate=48000, duration_s=0.02)
        self.assertEqual(len(replace_calls), 1)
        self.assertEqual(replace_calls[0][1], os.path.abspath(out_wav))
        self.assertEqual(
            [n for n in os.listdir(out_dir) if n.startswith(".tmp_lab_")], []
        )

        # Cleanup temp files if os.replace fails
        with mock.patch("os.replace", side_effect=OSError(errno.EIO, "replace failed")):
            with self.assertRaises(OSError):
                acoustic_probe.generate_stimulus_wav(
                    os.path.join(out_dir, "failed.wav"), sample_rate=48000, duration_s=0.02
                )
        self.assertFalse(os.path.exists(os.path.join(out_dir, "failed.wav")))
        self.assertEqual(
            [n for n in os.listdir(out_dir) if n.startswith(".tmp_lab_")], []
        )


if __name__ == "__main__":
    unittest.main()
