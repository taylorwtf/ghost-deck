#!/usr/bin/env python3
"""Offline unit tests for talk_ptt MAX_DUR/ALSA lock and lab acoustic_probe."""

import fcntl
import json
import math
import os
import random
import shutil
import stat
import struct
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
            "LOCK": talk_ptt.LOCK,
            "ALSA_LOCK": talk_ptt.ALSA_LOCK,
            "ALSA_LOCK_TIMEOUT": talk_ptt.ALSA_LOCK_TIMEOUT,
            "ALSA_LOCK_POLL_INTERVAL": talk_ptt.ALSA_LOCK_POLL_INTERVAL,
            "TALK_DIR": talk_ptt.TALK_DIR,
            "TALK_JSONL": talk_ptt.TALK_JSONL,
            "ALERTS": talk_ptt.ALERTS,
            "TINYCAP": talk_ptt.TINYCAP,
            "MAX_DUR": talk_ptt.MAX_DUR,
            "GAP": talk_ptt.GAP,
        }
        talk_ptt.LOCK = os.path.join(self.tmpdir, "talk_ptt.lock")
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
        talk_ptt.touch_last = 0.0
        talk_ptt.touch_last_mono = 0.0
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
        for k, v in self.orig.items():
            setattr(talk_ptt, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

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

    def _wait_ready(self, rec_path, timeout_s=2.0):
        ready_path = rec_path + ".ready"
        deadline = time.monotonic() + timeout_s
        while not os.path.exists(ready_path) and time.monotonic() < deadline:
            time.sleep(0.01)

    def _spawn_lock_holder(self, hold_s=None):
        import subprocess

        ready_file = os.path.join(self.tmpdir, f"holder_{time.monotonic_ns()}.ready")
        code = (
            "import fcntl, sys, time\n"
            "lock_path, ready_path, hold_arg = sys.argv[1], sys.argv[2], sys.argv[3]\n"
            "fh = open(lock_path, 'a+')\n"
            "fcntl.flock(fh, fcntl.LOCK_EX)\n"
            "fh.seek(0); fh.truncate(0); fh.write('probe:holder\\n'); fh.flush()\n"
            "with open(ready_path, 'w') as rf:\n"
            "    rf.write('locked')\n"
            "if hold_arg == 'forever':\n"
            "    while True:\n"
            "        time.sleep(0.05)\n"
            "else:\n"
            "    time.sleep(float(hold_arg))\n"
            "fcntl.flock(fh, fcntl.LOCK_UN)\n"
            "fh.close()\n"
        )
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                code,
                talk_ptt.ALSA_LOCK,
                ready_file,
                "forever" if hold_s is None else str(hold_s),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 3.0
        while not os.path.exists(ready_file) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(os.path.exists(ready_file), "lock holder subprocess did not acquire lock")
        return proc

    def test_backward_wall_clock_step_still_enforces_max_dur_and_positive_dur(self):
        talk_ptt.slots.add(0)
        talk_ptt.start_rec(10000.0, now_mono=500.0)
        self.assertTrue(talk_ptt.active)
        self._wait_ready(talk_ptt.rec_path)
        self.assertTrue(talk_ptt.rec_path.endswith("talk_10000.wav"))

        # Wall clock jumps backward by 3600s; monotonic is just under MAX_DUR (59.9s)
        talk_ptt.check_timeouts(now=6459.9, now_mono=559.9)
        self.assertTrue(talk_ptt.active)

        # Monotonic reaches MAX_DUR (60.0s) while wall clock is still 3600s behind
        talk_ptt.check_timeouts(now=6460.0, now_mono=560.0)
        self.assertFalse(talk_ptt.active)
        self.assertIsNone(talk_ptt.rec_proc)
        self.assertIsNone(talk_ptt.alsa_lock_fh)

        with open(talk_ptt.TALK_JSONL, "r", encoding="utf-8") as fh:
            rec = json.loads(fh.readline())
        self.assertEqual(rec["why"], "max-dur")
        self.assertEqual(rec["ts"], 10000.0)
        self.assertEqual(rec["ts_end"], 6460.0)
        self.assertEqual(rec["dur"], 60.0)
        self.assertGreaterEqual(rec["dur"], 0.0)

    def test_backward_wall_clock_step_still_enforces_fp_gap(self):
        talk_ptt.touch_last = 10000.0
        talk_ptt.touch_last_mono = 500.0
        talk_ptt.start_rec(10000.0, now_mono=500.0)
        self.assertTrue(talk_ptt.active)
        self._wait_ready(talk_ptt.rec_path)

        # Wall clock jumps backward by 3600s; monotonic silence is 1.4s (< GAP=1.5s)
        talk_ptt.check_timeouts(now=6401.4, now_mono=501.4)
        self.assertTrue(talk_ptt.active)

        # Monotonic silence reaches GAP (1.5s) despite backward wall-clock step
        talk_ptt.check_timeouts(now=6401.5, now_mono=501.5)
        self.assertFalse(talk_ptt.active)
        self.assertIsNone(talk_ptt.alsa_lock_fh)

        with open(talk_ptt.TALK_JSONL, "r", encoding="utf-8") as fh:
            rec = json.loads(fh.readline())
        self.assertEqual(rec["why"], "fp-gap")
        self.assertEqual(rec["dur"], 1.5)
        self.assertGreaterEqual(rec["dur"], 0.0)

    def test_stop_rec_clamps_negative_duration_to_zero(self):
        talk_ptt.start_rec(2000.0, now_mono=500.0)
        self._wait_ready(talk_ptt.rec_path)
        talk_ptt.stop_rec(1500.0, "ts-up", now_mono=400.0)

        with open(talk_ptt.TALK_JSONL, "r", encoding="utf-8") as fh:
            rec = json.loads(fh.readline())
        self.assertEqual(rec["dur"], 0.0)
        self.assertEqual(rec["ts"], 2000.0)
        self.assertEqual(rec["ts_end"], 1500.0)

    def test_acquire_alsa_lock_times_out_when_held_by_other_process(self):
        holder = self._spawn_lock_holder(hold_s=None)
        try:
            talk_ptt.ALSA_LOCK_TIMEOUT = 0.12
            talk_ptt.ALSA_LOCK_POLL_INTERVAL = 0.01
            t0 = time.monotonic()
            with self.assertRaises(talk_ptt.AlsaLockTimeoutError):
                talk_ptt._acquire_alsa_lock()
            elapsed = time.monotonic() - t0
            self.assertGreaterEqual(elapsed, 0.10)
            self.assertLess(elapsed, 0.5)
            self.assertIsNone(talk_ptt.alsa_lock_fh)
            self.assertFalse(talk_ptt.active)
            # Lock file contents owned by holder must not have been truncated
            with open(talk_ptt.ALSA_LOCK, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read().strip(), "probe:holder")
        finally:
            holder.terminate()
            holder.wait(timeout=5)

    def test_acquire_alsa_lock_succeeds_if_released_before_deadline(self):
        holder = self._spawn_lock_holder(hold_s=0.06)
        try:
            talk_ptt.ALSA_LOCK_TIMEOUT = 0.4
            talk_ptt.ALSA_LOCK_POLL_INTERVAL = 0.01
            talk_ptt._acquire_alsa_lock()
            self.assertIsNotNone(talk_ptt.alsa_lock_fh)
            with open(talk_ptt.ALSA_LOCK, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read().strip(), f"talk_ptt:{os.getpid()}")
        finally:
            talk_ptt._release_alsa_lock()
            holder.wait(timeout=5)

    def test_main_catches_alsa_lock_contention_logs_alert_and_continues_evdev(self):
        from unittest import mock

        class _StopLoop(Exception):
            pass

        class _FakeNode:
            def __init__(self, batches):
                self._batches = list(batches)
                self._buf = b""

            def advance_batch(self):
                if self._batches:
                    self._buf += self._batches.pop(0)

            def read(self, n):
                if len(self._buf) < n:
                    return b""
                chunk = self._buf[:n]
                self._buf = self._buf[n:]
                return chunk

        ev_down_1 = talk_ptt.EVT.pack(0, 0, 3, talk_ptt.TRACKING_ID, 1)
        ev_up_1 = talk_ptt.EVT.pack(0, 0, 3, talk_ptt.TRACKING_ID, -1)
        ev_down_2 = talk_ptt.EVT.pack(0, 0, 3, talk_ptt.TRACKING_ID, 2)
        ev_up_2 = talk_ptt.EVT.pack(0, 0, 3, talk_ptt.TRACKING_ID, -1)

        fake_ts = _FakeNode([ev_down_1 + ev_up_1, ev_down_2 + ev_up_2])
        fake_ts.advance_batch()

        holder = self._spawn_lock_holder(hold_s=None)
        talk_ptt.ALSA_LOCK_TIMEOUT = 0.08
        talk_ptt.ALSA_LOCK_POLL_INTERVAL = 0.01

        real_sleep = time.sleep
        loop_iter = {"n": 0}
        post_pass1 = {}

        def fake_open_node(path):
            if path == "/dev/input/event1":
                return fake_ts
            raise OSError("no event2")

        def fake_sleep(secs):
            # Only intercept main()'s 0.05s loop sleep; let lock retry poll sleeps run normally
            if secs == 0.05:
                loop_iter["n"] += 1
                if loop_iter["n"] == 1:
                    post_pass1["active"] = talk_ptt.active
                    post_pass1["alsa_lock_fh"] = talk_ptt.alsa_lock_fh
                    post_pass1["slots"] = set(talk_ptt.slots)
                    holder.terminate()
                    holder.wait(timeout=5)
                    fake_ts.advance_batch()
                    return
                raise _StopLoop()
            real_sleep(secs)

        acquired_locks = []
        real_acquire_lock = talk_ptt.acquire_lock

        def tracking_acquire_lock(lock_path=None):
            lf = real_acquire_lock(lock_path)
            if lf is not None:
                acquired_locks.append(lf)
            return lf

        try:
            with (
                mock.patch.object(talk_ptt, "acquire_lock", side_effect=tracking_acquire_lock),
                mock.patch.object(talk_ptt, "open_node", side_effect=fake_open_node),
                mock.patch.object(talk_ptt.time, "sleep", side_effect=fake_sleep),
            ):
                with self.assertRaises(_StopLoop):
                    talk_ptt.main()
        finally:
            for lf in acquired_locks:
                try:
                    lf.close()
                except OSError:
                    pass
            if holder.poll() is None:
                holder.terminate()
                holder.wait(timeout=5)

        self.assertFalse(post_pass1["active"])
        self.assertIsNone(post_pass1["alsa_lock_fh"])
        self.assertEqual(post_pass1["slots"], set())

        with open(talk_ptt.ALERTS, "r", encoding="utf-8") as fh:
            alerts = [json.loads(line) for line in fh if line.strip()]
        self.assertTrue(
            any("alsa-busy" in a.get("detail", "") for a in alerts),
            f"Expected alsa-busy alert, got: {alerts}",
        )

        with open(talk_ptt.TALK_JSONL, "r", encoding="utf-8") as fh:
            recs = [json.loads(line) for line in fh if line.strip()]
        talk_recs = [r for r in recs if r.get("type") == "talk"]
        self.assertEqual(len(talk_recs), 1)
        self.assertEqual(talk_recs[0]["why"], "ts-up")
        self.assertGreaterEqual(talk_recs[0]["dur"], 0.0)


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
            "n = int(rate * 0.25)\n"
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


if __name__ == "__main__":
    unittest.main()
