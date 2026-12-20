#!/usr/bin/python3
"""Isolated lab probe for 48/96 kHz ALSA capture and 19-21 kHz acoustic/Doppler sensing.

Runs completely outside deck_watchdog.sh, rf_collector.py, deck_server.py, and index.html.
Uses only Python stdlib (offline-first) and coordinates /root/deck/alsa_pcm0c8.lock via
non-blocking flock so deck/talk_ptt.py always retains top priority on ALSA PCM 0,8.

Operating rules:
  - ZERO-MOCK: emits STANDBY_ALSA_BUSY, STANDBY_UNSUPPORTED_RATE, or STANDBY_NO_BINARY
    when hardware is busy, unsupported, or missing; never synthesizes fake captured audio
    frames or FFT bins.
  - SHORT WINDOWS: 1.0 to 2.0 s capture windows with immediate yield on SIGTERM/SIGINT.
  - CLEANUP: child tinycap/tinyplay processes are always terminated and reaped in finally
    blocks so zero orphaned processes remain and flock is released promptly.
"""

import argparse
import json
import math
import os
import signal
import struct
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

try:
    from deck.lab.gates import (
        DEFAULT_MIN_SOAK_DURATION_SEC,
        DEFAULT_PIPELINE_PROC_PATTERNS,
        DEFAULT_RSS_BUDGET_MB,
        assemble_gate_report,
        evaluate_soak_gate,
        run_gates_cli,
        run_rss_soak,
    )
    from deck.lab.runtime import (
        LabInstanceLock,
        lab_runtime_path,
        load_json_opt,
        write_json_atomic as _runtime_write_json_atomic,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.abspath(__file__))
    if _lab_dir not in sys.path:
        sys.path.insert(0, _lab_dir)
    from gates import (  # type: ignore
        DEFAULT_MIN_SOAK_DURATION_SEC,
        DEFAULT_PIPELINE_PROC_PATTERNS,
        DEFAULT_RSS_BUDGET_MB,
        assemble_gate_report,
        evaluate_soak_gate,
        run_gates_cli,
        run_rss_soak,
    )
    from runtime import (  # type: ignore
        LabInstanceLock,
        lab_runtime_path,
        load_json_opt,
        write_json_atomic as _runtime_write_json_atomic,
    )

TINYCAP = "/system/bin/tinycap"
TINYPLAY = "/system/bin/tinyplay"
ALSA_LOCK = "/root/deck/alsa_pcm0c8.lock"
OUT_PATH = str(lab_runtime_path("acoustic_probe", "lab_acoustic.json"))
DEFAULT_OUT_DIR = Path(OUT_PATH).parent

ALSA_CARD = 0
ALSA_CAPTURE_DEV = 8
DEFAULT_RATES = (48000, 96000)
DEFAULT_CHANNELS = (1, 2)
DEFAULT_BITS = 16
DEFAULT_WINDOW_S = 1.5
MIN_WINDOW_S = 1.0
MAX_WINDOW_S = 2.0
DEFAULT_CARRIER_HZ = 19000.0
DEFAULT_CHIRP_END_HZ = 21000.0

STANDBY_ALSA_BUSY = "STANDBY_ALSA_BUSY"
STANDBY_UNSUPPORTED_RATE = "STANDBY_UNSUPPORTED_RATE"
STANDBY_NO_BINARY = "STANDBY_NO_BINARY"

UNVERIFIED_HARDWARE_ASSUMPTIONS = {
    "codec_48khz_96khz_support": "UNVERIFIED_ON_DEVICE",
    "microphone_rolloff_above_18khz": "UNVERIFIED_ON_DEVICE",
    "dual_mic_stereo_routing": "UNVERIFIED_ON_DEVICE",
    "concurrent_tinyplay_capture_duplex": "UNVERIFIED_ON_DEVICE",
}

_STOP_REQUESTED = False


def _handle_stop_signal(signum, _frame):
    global _STOP_REQUESTED
    _STOP_REQUESTED = True


def install_signal_handlers():
    """Install SIGTERM/SIGINT handlers so the probe yields immediately."""
    signal.signal(signal.SIGTERM, _handle_stop_signal)
    signal.signal(signal.SIGINT, _handle_stop_signal)


def reset_stop_flag():
    global _STOP_REQUESTED
    _STOP_REQUESTED = False


def stop_requested():
    return _STOP_REQUESTED


def is_executable(path):
    return bool(path) and os.path.isfile(path) and os.access(path, os.X_OK)


def acquire_alsa_lock_nb(lock_path=ALSA_LOCK):
    """Attempt a non-blocking exclusive flock on ALSA_LOCK via ``LabInstanceLock``.

    Returns an acquired ``LabInstanceLock`` handle on success, or ``None`` if
    another process (e.g. talk_ptt.py) holds the lock or the path is unsafe.
    """
    lock = LabInstanceLock(lock_path)
    res = lock.try_acquire()
    if not res.acquired:
        return None
    return lock


def release_alsa_lock(fh):
    if fh is None:
        return
    if hasattr(fh, "release"):
        fh.release()
        return
    try:
        fh.close()
    except OSError:
        pass


def _stop_child(proc, prefer_sigint=False, sigint_timeout=3.0):
    """Stop and reap a child process without leaving orphans. Returns exit code."""
    if proc is None:
        return None
    rc = proc.poll()
    if rc is not None:
        return rc
    if prefer_sigint:
        try:
            proc.send_signal(signal.SIGINT)
            return proc.wait(timeout=sigint_timeout)
        except subprocess.TimeoutExpired:
            pass
        except OSError:
            return proc.poll()
    try:
        proc.terminate()
        return proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        pass
    except OSError:
        return proc.poll()
    try:
        proc.kill()
        return proc.wait(timeout=2.0)
    except Exception:
        return proc.poll()


def read_wav_pcm16(wav_path):
    """Read a 16-bit PCM WAV file into per-channel normalized float lists [-1.0, 1.0].

    Returns dict with sample_rate, channels, sampwidth, n_frames, channel_samples,
    channel_rms, and non_zero_frames; or raises ValueError / wave.Error / OSError.
    """
    with wave.open(wav_path, "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        sample_rate = wf.getframerate()
        n_frames = wf.getnframes()
        if sampwidth != 2 or channels < 1 or sample_rate <= 0:
            raise ValueError(
                "unsupported WAV format: ch=%d width=%d rate=%d"
                % (channels, sampwidth, sample_rate)
            )
        raw = wf.readframes(n_frames)

    actual_frames = len(raw) // (2 * channels)
    if actual_frames <= 0:
        return {
            "sample_rate": sample_rate,
            "channels": channels,
            "sampwidth": sampwidth,
            "n_frames": 0,
            "channel_samples": [[] for _ in range(channels)],
            "channel_rms": [0.0 for _ in range(channels)],
            "non_zero_frames": 0,
        }

    total_samples = actual_frames * channels
    ints = struct.unpack("<%dh" % total_samples, raw[: total_samples * 2])

    channel_samples = [[] for _ in range(channels)]
    channel_sq = [0.0 for _ in range(channels)]
    non_zero_frames = 0
    inv_scale = 1.0 / 32768.0

    if channels == 1:
        ch0 = channel_samples[0]
        sq0 = 0.0
        for s in ints:
            if s != 0:
                non_zero_frames += 1
            v = s * inv_scale
            ch0.append(v)
            sq0 += v * v
        channel_sq[0] = sq0
    else:
        for i in range(0, total_samples, channels):
            frame_nz = False
            for c in range(channels):
                s = ints[i + c]
                if s != 0:
                    frame_nz = True
                v = s * inv_scale
                channel_samples[c].append(v)
                channel_sq[c] += v * v
            if frame_nz:
                non_zero_frames += 1

    channel_rms = [math.sqrt(sq / actual_frames) for sq in channel_sq]
    return {
        "sample_rate": sample_rate,
        "channels": channels,
        "sampwidth": sampwidth,
        "n_frames": actual_frames,
        "channel_samples": channel_samples,
        "channel_rms": channel_rms,
        "non_zero_frames": non_zero_frames,
    }


def _fft_radix2(buf):
    """In-place iterative radix-2 Cooley-Tukey FFT on a list of complex numbers."""
    n = len(buf)
    if n <= 1:
        return buf
    if n & (n - 1) != 0:
        raise ValueError("FFT length must be a power of 2")

    # Bit-reversal permutation
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j ^= bit
        if i < j:
            buf[i], buf[j] = buf[j], buf[i]

    size = 2
    while size <= n:
        half = size >> 1
        angle = -2.0 * math.pi / size
        w_step = complex(math.cos(angle), math.sin(angle))
        for start in range(0, n, size):
            w = 1.0 + 0.0j
            for k in range(half):
                u = buf[start + k]
                v = buf[start + k + half] * w
                buf[start + k] = u + v
                buf[start + k + half] = u - v
                w *= w_step
        size <<= 1
    return buf


def _choose_fft_size(sample_rate, n_samples):
    """Choose a power-of-2 FFT size targeting ~5.86 Hz bin width (<= 16384)."""
    target = 16384 if sample_rate >= 80000 else 8192
    n = target
    while n > n_samples and n > 256:
        n >>= 1
    if n > n_samples:
        # Largest power of 2 <= n_samples
        p = 1
        while (p << 1) <= n_samples:
            p <<= 1
        return p
    return n


def compute_psd(samples, sample_rate, max_frames=4):
    """Compute Welch-averaged one-sided power spectral density using a Hann window.

    Returns (freqs_hz, power_bins, fft_size, frames_averaged).
    """
    n_samples = len(samples)
    if n_samples < 64:
        return [], [], 0, 0

    n_fft = _choose_fft_size(sample_rate, n_samples)
    if n_fft < 64:
        return [], [], 0, 0

    window = [
        0.5 * (1.0 - math.cos(2.0 * math.pi * i / (n_fft - 1)))
        for i in range(n_fft)
    ]
    win_norm = sum(w * w for w in window)

    hop = n_fft // 2
    starts = list(range(0, n_samples - n_fft + 1, hop))
    if not starts:
        starts = [0]
    if len(starts) > max_frames:
        # Spread frames evenly across the capture window
        step = (len(starts) - 1) / float(max_frames - 1)
        starts = [starts[int(round(i * step))] for i in range(max_frames)]

    half_bins = n_fft // 2 + 1
    psd = [0.0] * half_bins

    for st in starts:
        buf = [complex(samples[st + i] * window[i], 0.0) for i in range(n_fft)]
        _fft_radix2(buf)
        for k in range(half_bins):
            c = buf[k]
            psd[k] += (c.real * c.real + c.imag * c.imag) / win_norm

    n_avg = len(starts)
    inv_avg = 1.0 / n_avg
    psd = [p * inv_avg for p in psd]
    df = float(sample_rate) / float(n_fft)
    freqs = [k * df for k in range(half_bins)]
    return freqs, psd, n_fft, n_avg


def _median(values):
    if not values:
        return 0.0
    s = sorted(values)
    m = len(s)
    mid = m // 2
    if m % 2 == 1:
        return s[mid]
    return 0.5 * (s[mid - 1] + s[mid])


def analyze_spectrum(
    samples,
    sample_rate,
    carrier_hz=DEFAULT_CARRIER_HZ,
    doppler_min_hz=20.0,
    doppler_max_hz=200.0,
    noise_inner_hz=250.0,
    noise_outer_hz=1000.0,
):
    """Measure carrier bin energy vs adjacent noise floor and +/-20..200 Hz Doppler sidebands.

    Returns a dictionary of spectral metrics or None if Nyquist / sample count is insufficient.
    """
    nyquist = sample_rate / 2.0
    if carrier_hz <= 0 or carrier_hz >= nyquist - doppler_min_hz:
        return None

    freqs, psd, n_fft, n_avg = compute_psd(samples, sample_rate)
    if not freqs:
        return None

    df = float(sample_rate) / float(n_fft)
    carrier_half_bw = max(15.0, df * 1.5)
    # Keep carrier search strictly inside doppler_min_hz so sidebands never overlap carrier
    carrier_half_bw = min(carrier_half_bw, doppler_min_hz * 0.9)

    carrier_bins = [
        i for i, f in enumerate(freqs) if abs(f - carrier_hz) <= carrier_half_bw
    ]
    if not carrier_bins:
        nearest = min(range(len(freqs)), key=lambda i: abs(freqs[i] - carrier_hz))
        carrier_bins = [nearest]

    carrier_peak_idx = max(carrier_bins, key=lambda i: psd[i])
    carrier_peak_hz = freqs[carrier_peak_idx]
    carrier_peak_power = psd[carrier_peak_idx]

    lower_lo = carrier_hz - doppler_max_hz
    lower_hi = carrier_hz - doppler_min_hz
    upper_lo = carrier_hz + doppler_min_hz
    upper_hi = min(nyquist - df, carrier_hz + doppler_max_hz)

    lower_bins = [i for i, f in enumerate(freqs) if lower_lo <= f <= lower_hi]
    upper_bins = [i for i, f in enumerate(freqs) if upper_lo <= f <= upper_hi]

    noise_lo_1 = max(df, carrier_hz - noise_outer_hz)
    noise_hi_1 = max(df, carrier_hz - noise_inner_hz)
    noise_lo_2 = carrier_hz + noise_inner_hz
    noise_hi_2 = min(nyquist - df, carrier_hz + noise_outer_hz)

    noise_powers = [
        psd[i]
        for i, f in enumerate(freqs)
        if (noise_lo_1 <= f <= noise_hi_1) or (noise_lo_2 <= f <= noise_hi_2)
    ]
    eps = 1e-20
    noise_floor_power = max(_median(noise_powers), eps)

    snr_db = 10.0 * math.log10(max(carrier_peak_power, eps) / noise_floor_power)

    def _sideband_stats(bin_indices):
        if not bin_indices:
            return {
                "peak_hz": None,
                "shift_hz": None,
                "peak_power": 0.0,
                "band_energy": 0.0,
                "peak_snr_db": None,
            }
        pk_idx = max(bin_indices, key=lambda i: psd[i])
        pk_pow = psd[pk_idx]
        pk_hz = freqs[pk_idx]
        energy = sum(psd[i] for i in bin_indices)
        sb_snr = 10.0 * math.log10(max(pk_pow, eps) / noise_floor_power)
        return {
            "peak_hz": round(pk_hz, 2),
            "shift_hz": round(pk_hz - carrier_hz, 2),
            "peak_power": pk_pow,
            "band_energy": energy,
            "peak_snr_db": round(sb_snr, 2),
        }

    lower = _sideband_stats(lower_bins)
    upper = _sideband_stats(upper_bins)

    if upper["peak_power"] >= lower["peak_power"]:
        dom_shift = upper["shift_hz"]
        dom_snr = upper["peak_snr_db"]
    else:
        dom_shift = lower["shift_hz"]
        dom_snr = lower["peak_snr_db"]

    asymmetry_db = 10.0 * math.log10(
        max(upper["band_energy"], eps) / max(lower["band_energy"], eps)
    )

    return {
        "fft_size": n_fft,
        "frames_averaged": n_avg,
        "bin_width_hz": round(df, 3),
        "carrier_target_hz": carrier_hz,
        "carrier_peak_hz": round(carrier_peak_hz, 2),
        "carrier_peak_power": carrier_peak_power,
        "noise_floor_power": noise_floor_power,
        "snr_db": round(snr_db, 2),
        "doppler_band_hz": [doppler_min_hz, doppler_max_hz],
        "doppler": {
            "lower": lower,
            "upper": upper,
            "dominant_shift_hz": dom_shift,
            "dominant_snr_db": dom_snr,
            "asymmetry_db": round(asymmetry_db, 2),
        },
    }


def generate_stimulus_wav(
    wav_path,
    sample_rate=48000,
    duration_s=1.5,
    waveform="sine",
    freq_start_hz=DEFAULT_CARRIER_HZ,
    freq_end_hz=DEFAULT_CHIRP_END_HZ,
    amplitude=0.4,
    sweep_s=0.1,
):
    """Generate a local 16-bit mono stimulus WAV for optional active tinyplay transmission."""
    n_frames = max(1, int(round(sample_rate * duration_s)))
    amp = max(0.0, min(0.95, float(amplitude)))
    scale = 32767.0 * amp

    samples = []
    if waveform == "sine":
        w = 2.0 * math.pi * float(freq_start_hz) / float(sample_rate)
        for i in range(n_frames):
            samples.append(int(round(scale * math.sin(w * i))))
    elif waveform == "fmcw":
        sweep_frames = max(1, int(round(sample_rate * float(sweep_s))))
        f0 = float(freq_start_hz)
        bw = float(freq_end_hz) - f0
        t_sweep = sweep_frames / float(sample_rate)
        k = bw / t_sweep
        for i in range(n_frames):
            t = (i % sweep_frames) / float(sample_rate)
            phase = 2.0 * math.pi * (f0 * t + 0.5 * k * t * t)
            samples.append(int(round(scale * math.sin(phase))))
    else:
        raise ValueError("unsupported stimulus waveform: %s" % waveform)

    with wave.open(wav_path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(struct.pack("<%dh" % len(samples), *samples))
    return wav_path


def run_capture_probe(
    rate,
    channels,
    window_s=DEFAULT_WINDOW_S,
    carrier_hz=DEFAULT_CARRIER_HZ,
    tinycap_bin=TINYCAP,
    tinyplay_bin=TINYPLAY,
    alsa_lock=ALSA_LOCK,
    active_mode=False,
    stimulus_waveform="sine",
    chirp_end_hz=DEFAULT_CHIRP_END_HZ,
    card=ALSA_CARD,
    capture_dev=ALSA_CAPTURE_DEV,
    play_dev=None,
):
    """Run a single bounded capture probe under non-blocking ALSA_LOCK.

    Never synthesizes fake audio frames or FFT bins on error or standby.
    """
    window_s = max(0.05, min(MAX_WINDOW_S, float(window_s)))
    base = {
        "rate_hz": int(rate),
        "channels": int(channels),
        "bits": DEFAULT_BITS,
        "window_s": window_s,
        "active_mode": bool(active_mode),
        "status": None,
        "returncode": None,
        "clean_sigint_exit": False,
        "n_frames": 0,
        "non_zero_frames": 0,
        "channel_rms": None,
        "spectrum": None,
    }

    if not is_executable(tinycap_bin):
        base["status"] = STANDBY_NO_BINARY
        base["detail"] = "missing executable: %s" % tinycap_bin
        return base

    if active_mode and not is_executable(tinyplay_bin):
        base["status"] = STANDBY_NO_BINARY
        base["detail"] = "missing executable: %s" % tinyplay_bin
        return base

    if stop_requested():
        base["status"] = STANDBY_ALSA_BUSY
        base["detail"] = "yielded on stop signal"
        return base

    lock_fh = acquire_alsa_lock_nb(alsa_lock)
    if lock_fh is None:
        base["status"] = STANDBY_ALSA_BUSY
        base["detail"] = "lock held: %s" % alsa_lock
        return base

    cap_proc = None
    play_proc = None
    cap_wav = None
    stim_wav = None
    try:
        fd_cap, cap_wav = tempfile.mkstemp(prefix="lab_cap_", suffix=".wav")
        os.close(fd_cap)

        if active_mode:
            fd_stim, stim_wav = tempfile.mkstemp(prefix="lab_stim_", suffix=".wav")
            os.close(fd_stim)
            generate_stimulus_wav(
                stim_wav,
                sample_rate=rate,
                duration_s=window_s + 0.25,
                waveform=stimulus_waveform,
                freq_start_hz=carrier_hz,
                freq_end_hz=chirp_end_hz,
            )

        cap_cmd = [
            tinycap_bin,
            cap_wav,
            "-D",
            str(card),
            "-d",
            str(capture_dev),
            "-c",
            str(channels),
            "-b",
            str(DEFAULT_BITS),
            "-r",
            str(rate),
        ]
        cap_proc = subprocess.Popen(
            cap_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )

        if active_mode:
            play_cmd = [tinyplay_bin, stim_wav, "-D", str(card)]
            if play_dev is not None:
                play_cmd.extend(["-d", str(play_dev)])
            play_proc = subprocess.Popen(
                play_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )

        deadline = time.monotonic() + window_s
        while time.monotonic() < deadline:
            if stop_requested():
                break
            if cap_proc.poll() is not None:
                break
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))

        rc = _stop_child(cap_proc, prefer_sigint=True, sigint_timeout=3.0)
        base["returncode"] = rc
        base["clean_sigint_exit"] = (rc == 0)

        if play_proc is not None:
            _stop_child(play_proc, prefer_sigint=False)

        if stop_requested():
            base["status"] = STANDBY_ALSA_BUSY
            base["detail"] = "yielded on stop signal"
            return base

        if rc != 0:
            base["status"] = STANDBY_UNSUPPORTED_RATE
            base["detail"] = "tinycap exited with code %s" % rc
            return base

        try:
            pcm = read_wav_pcm16(cap_wav)
        except Exception as exc:
            base["status"] = STANDBY_UNSUPPORTED_RATE
            base["detail"] = "invalid wav output: %s" % exc
            return base

        base["n_frames"] = pcm["n_frames"]
        base["non_zero_frames"] = pcm["non_zero_frames"]
        base["channel_rms"] = [round(r, 6) for r in pcm["channel_rms"]]

        if pcm["n_frames"] <= 0 or pcm["non_zero_frames"] <= 0:
            base["status"] = STANDBY_UNSUPPORTED_RATE
            base["detail"] = "empty or all-zero PCM capture"
            return base

        spec = analyze_spectrum(
            pcm["channel_samples"][0],
            sample_rate=pcm["sample_rate"],
            carrier_hz=carrier_hz,
        )
        base["spectrum"] = spec
        base["status"] = "OK"
        return base
    finally:
        _stop_child(play_proc, prefer_sigint=False)
        _stop_child(cap_proc, prefer_sigint=True, sigint_timeout=2.0)
        release_alsa_lock(lock_fh)
        for path in (cap_wav, stim_wav):
            if path and os.path.exists(path):
                try:
                    os.unlink(path)
                except OSError:
                    pass


def evaluate_graduation_gates(probes, active_probe=None, min_snr_db=10.0):
    """Evaluate graduation gates from real measured probe results."""
    all_runs = list(probes)
    if active_probe is not None:
        all_runs.append(active_probe)

    gate1_pass = any(
        p.get("status") == "OK"
        and p.get("rate_hz") in (48000, 96000)
        and p.get("clean_sigint_exit") is True
        and (p.get("non_zero_frames") or 0) > 0
        for p in all_runs
    )

    gate2_pass = False
    for p in all_runs:
        if p.get("status") != "OK":
            continue
        spec = p.get("spectrum")
        if not spec:
            continue
        snr = spec.get("snr_db")
        dop = spec.get("doppler") or {}
        dom_snr = dop.get("dominant_snr_db")
        if (snr is not None and snr >= min_snr_db) or (
            dom_snr is not None and dom_snr >= min_snr_db
        ):
            gate2_pass = True
            break

    return {
        "gate_1_high_rate_capture": {
            "requirement": "On-device tinycap at 48 kHz or 96 kHz produces non-zero 16-bit PCM frames with clean SIGINT exit.",
            "status": "PASS" if gate1_pass else "FAIL",
        },
        "gate_2_signal_and_doppler": {
            "requirement": ">= 10 dB SNR on 19 kHz tone or repeatable hand-motion Doppler shifts (+/- 20 to 200 Hz) at 0.3 to 1.0 m.",
            "status": "PASS" if gate2_pass else "FAIL",
        },
        "gate_3_ptt_soak": {
            "requirement": "Soak run with zero missed PTT triggers in talk_ptt.py and zero orphaned tinycap or tinyplay processes.",
            "status": "UNVERIFIED_ON_DEVICE",
        },
        "ready_for_production_graduation": False,
    }


def evaluate_gate_1(out_dir=DEFAULT_OUT_DIR):
    """Gate 1: High-rate 48/96 kHz tinycap capture produces non-zero PCM with clean SIGINT."""
    report_path = Path(out_dir) / Path(OUT_PATH).name
    report = load_json_opt(report_path)
    if not report:
        return {
            "gate": 1,
            "name": "high_rate_pcm_capture",
            "status": "PENDING",
            "reason": f"no acoustic probe report found at {report_path}",
        }

    overall = report.get("status")
    if overall in (STANDBY_ALSA_BUSY, STANDBY_NO_BINARY):
        return {
            "gate": 1,
            "name": "high_rate_pcm_capture",
            "status": "PENDING",
            "reason": f"latest acoustic probe ran in standby ({overall})",
        }

    gates = report.get("graduation_gates") or evaluate_graduation_gates(
        report.get("probes") or [],
        report.get("active_probe"),
    )
    g1 = gates.get("gate_1_high_rate_capture") or {}
    if g1.get("status") == "PASS":
        return {
            "gate": 1,
            "name": "high_rate_pcm_capture",
            "status": "PASS",
            "reason": "verified 48/96 kHz non-zero 16-bit PCM capture with clean SIGINT exit",
        }
    return {
        "gate": 1,
        "name": "high_rate_pcm_capture",
        "status": "FAIL",
        "reason": f"48/96 kHz capture check failed (probe status={overall})",
    }


def evaluate_gate_2(out_dir=DEFAULT_OUT_DIR):
    """Gate 2: >= 10 dB SNR on 19 kHz tone or repeatable hand-motion Doppler shift."""
    report_path = Path(out_dir) / Path(OUT_PATH).name
    report = load_json_opt(report_path)
    if not report:
        return {
            "gate": 2,
            "name": "signal_and_doppler_snr",
            "status": "PENDING",
            "reason": f"no acoustic probe report found at {report_path}",
        }

    overall = report.get("status")
    if overall in (STANDBY_ALSA_BUSY, STANDBY_NO_BINARY):
        return {
            "gate": 2,
            "name": "signal_and_doppler_snr",
            "status": "PENDING",
            "reason": f"latest acoustic probe ran in standby ({overall})",
        }

    gates = report.get("graduation_gates") or evaluate_graduation_gates(
        report.get("probes") or [],
        report.get("active_probe"),
    )
    g2 = gates.get("gate_2_signal_and_doppler") or {}
    if g2.get("status") == "PASS":
        return {
            "gate": 2,
            "name": "signal_and_doppler_snr",
            "status": "PASS",
            "reason": "verified >= 10 dB carrier or Doppler SNR on real capture",
        }
    return {
        "gate": 2,
        "name": "signal_and_doppler_snr",
        "status": "FAIL",
        "reason": "carrier and Doppler SNR below 10 dB threshold",
    }


def evaluate_gate_3(out_dir=DEFAULT_OUT_DIR):
    """Gate 3: 20-minute soak keeps combined pipeline RSS < 350 MB with zero OOM events."""
    return evaluate_soak_gate(
        out_dir,
        gate_number=3,
        gate_name="soak_20m_rss_under_350mb",
        soak_filename="latest_soak.json",
        min_duration_sec=DEFAULT_MIN_SOAK_DURATION_SEC,
        rss_budget_mb=DEFAULT_RSS_BUDGET_MB,
        use_nominal_duration=True,
    )


def evaluate_all_gates(out_dir=DEFAULT_OUT_DIR):
    """Assemble standardized Gates 1-4 graduation report via ``deck/lab/gates.py``."""
    g1 = evaluate_gate_1(out_dir)
    g2 = evaluate_gate_2(out_dir)
    g3 = evaluate_gate_3(out_dir)
    return assemble_gate_report(
        out_dir,
        [g1, g2, g3],
        gate4_name="production_promotion",
        ready_reason=(
            "Gates 1-3 passed; eligible for production promotion into "
            "deck/talk_ptt.py, deck/rf_collector.py, and deck/index.html"
        ),
        targets=[
            "deck/talk_ptt.py (shared ALSA PCM 0,8 lock coordination)",
            "deck/rf_collector.py (optional acoustic Doppler sensing status)",
            "deck/index.html (optional acoustic telemetry indicator)",
        ],
    )


def atomic_write_json(path, payload):
    _runtime_write_json_atomic(path, payload)


def run_probe_suite(
    rates=DEFAULT_RATES,
    channels=DEFAULT_CHANNELS,
    window_s=DEFAULT_WINDOW_S,
    carrier_hz=DEFAULT_CARRIER_HZ,
    active_mode=False,
    stimulus_waveform="sine",
    chirp_end_hz=DEFAULT_CHIRP_END_HZ,
    tinycap_bin=TINYCAP,
    tinyplay_bin=TINYPLAY,
    alsa_lock=ALSA_LOCK,
    out_path=OUT_PATH,
    card=ALSA_CARD,
    capture_dev=ALSA_CAPTURE_DEV,
    play_dev=None,
):
    """Run the 48/96 kHz mono/stereo probe matrix and optional active mode, writing JSON."""
    probes = []
    for rate in rates:
        for ch in channels:
            if stop_requested():
                probes.append(
                    {
                        "rate_hz": int(rate),
                        "channels": int(ch),
                        "bits": DEFAULT_BITS,
                        "window_s": window_s,
                        "active_mode": False,
                        "status": STANDBY_ALSA_BUSY,
                        "returncode": None,
                        "clean_sigint_exit": False,
                        "n_frames": 0,
                        "non_zero_frames": 0,
                        "channel_rms": None,
                        "spectrum": None,
                        "detail": "yielded on stop signal",
                    }
                )
                continue
            probes.append(
                run_capture_probe(
                    rate=rate,
                    channels=ch,
                    window_s=window_s,
                    carrier_hz=carrier_hz,
                    tinycap_bin=tinycap_bin,
                    tinyplay_bin=tinyplay_bin,
                    alsa_lock=alsa_lock,
                    active_mode=False,
                    card=card,
                    capture_dev=capture_dev,
                )
            )

    active_result = None
    if active_mode:
        # Prefer highest passing rate, else first configured rate
        passing_rates = [p["rate_hz"] for p in probes if p.get("status") == "OK"]
        active_rate = max(passing_rates) if passing_rates else int(rates[0])
        active_result = run_capture_probe(
            rate=active_rate,
            channels=1,
            window_s=window_s,
            carrier_hz=carrier_hz,
            tinycap_bin=tinycap_bin,
            tinyplay_bin=tinyplay_bin,
            alsa_lock=alsa_lock,
            active_mode=True,
            stimulus_waveform=stimulus_waveform,
            chirp_end_hz=chirp_end_hz,
            card=card,
            capture_dev=capture_dev,
            play_dev=play_dev,
        )

    statuses = [p["status"] for p in probes]
    if active_result is not None:
        statuses.append(active_result["status"])

    if any(s == "OK" for s in statuses):
        overall = "OK"
    elif any(s == STANDBY_ALSA_BUSY for s in statuses):
        overall = STANDBY_ALSA_BUSY
    elif any(s == STANDBY_NO_BINARY for s in statuses):
        overall = STANDBY_NO_BINARY
    else:
        overall = STANDBY_UNSUPPORTED_RATE

    payload = {
        "ts": time.strftime("%FT%T%z"),
        "status": overall,
        "mode": "active" if active_mode else "passive",
        "alsa_device": {"card": card, "capture_dev": capture_dev, "lock": alsa_lock},
        "unverified_hardware_assumptions": dict(UNVERIFIED_HARDWARE_ASSUMPTIONS),
        "probes": probes,
        "active_probe": active_result,
        "graduation_gates": evaluate_graduation_gates(probes, active_result),
    }

    if out_path:
        atomic_write_json(out_path, payload)
    return payload


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Isolated Ghost Deck lab acoustic probe (48/96 kHz + optional 19-21 kHz active Doppler)."
    )
    parser.add_argument(
        "--rates",
        default="48000,96000",
        help="Comma-separated sample rates in Hz (default: 48000,96000)",
    )
    parser.add_argument(
        "--channels",
        default="1,2",
        help="Comma-separated channel counts (default: 1,2)",
    )
    parser.add_argument(
        "--window",
        type=float,
        default=DEFAULT_WINDOW_S,
        help="Short capture window in seconds (1.0-2.0, default: 1.5)",
    )
    parser.add_argument(
        "--carrier",
        type=float,
        default=DEFAULT_CARRIER_HZ,
        help="Target carrier frequency in Hz for SNR/Doppler analysis (default: 19000)",
    )
    parser.add_argument(
        "--active",
        action="store_true",
        help="Enable active transmit mode via tinyplay while capturing with tinycap",
    )
    parser.add_argument(
        "--waveform",
        choices=("sine", "fmcw"),
        default="sine",
        help="Active mode stimulus waveform (default: sine)",
    )
    parser.add_argument(
        "--chirp-end",
        type=float,
        default=DEFAULT_CHIRP_END_HZ,
        help="FMCW chirp upper frequency in Hz (default: 21000)",
    )
    parser.add_argument("--tinycap", default=TINYCAP, help="Path to tinycap binary")
    parser.add_argument("--tinyplay", default=TINYPLAY, help="Path to tinyplay binary")
    parser.add_argument("--lock", default=ALSA_LOCK, help="Shared ALSA lock file path")
    parser.add_argument(
        "--output",
        default=OUT_PATH,
        help=f"Output JSON path (default: {OUT_PATH})",
    )
    parser.add_argument(
        "--gates",
        action="store_true",
        help="Evaluate standardized Gates 1-4 graduation report via deck/lab/gates.py.",
    )
    parser.add_argument(
        "--soak-seconds",
        type=float,
        default=None,
        help="Run a bounded RSS & OOM soak for N seconds and write latest_soak.json.",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help=f"Lab output directory for --gates / --soak-seconds (default: {DEFAULT_OUT_DIR})",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output for --gates or --soak-seconds.",
    )
    return parser.parse_args(argv)


def main(argv=None):
    install_signal_handlers()
    reset_stop_flag()
    args = parse_args(argv)
    if args.gates:
        cli_argv = ["--out-dir", str(args.out_dir)]
        if args.json:
            cli_argv.append("--json")
        return run_gates_cli(
            description="Evaluate acoustic_probe lab graduation gates (Gates 1-4).",
            banner="ACOUSTIC-PROBE GATES",
            default_out_dir=DEFAULT_OUT_DIR,
            evaluate_fn=lambda ns: evaluate_all_gates(ns.out_dir),
            argv=cli_argv,
        )
    if args.soak_seconds is not None:
        report = run_rss_soak(
            module_name="acoustic_probe",
            out_dir=args.out_dir,
            soak_seconds=args.soak_seconds,
            interval_sec=min(60.0, max(0.01, float(args.soak_seconds))),
            rss_budget_mb=DEFAULT_RSS_BUDGET_MB,
            proc_patterns=(
                *DEFAULT_PIPELINE_PROC_PATTERNS,
                "acoustic_probe.py",
                "talk_ptt.py",
                "tinycap",
                "tinyplay",
            ),
        )
        if args.json:
            sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
        else:
            sys.stdout.write(
                f"[ACOUSTIC-PROBE SOAK] status={report['status']} "
                f"peak_total={report['peak_total_rss_mb']}MB "
                f"(budget={report['rss_budget_mb']}MB) "
                f"oom={len(report['new_oom_events'])} "
                f"report={report['latest_file']}\n"
            )
        return 0 if report["status"] == "PASS" else 1
    rates = tuple(int(x.strip()) for x in args.rates.split(",") if x.strip())
    channels = tuple(int(x.strip()) for x in args.channels.split(",") if x.strip())
    window_s = max(MIN_WINDOW_S, min(MAX_WINDOW_S, args.window))
    result = run_probe_suite(
        rates=rates,
        channels=channels,
        window_s=window_s,
        carrier_hz=args.carrier,
        active_mode=args.active,
        stimulus_waveform=args.waveform,
        chirp_end_hz=args.chirp_end,
        tinycap_bin=args.tinycap,
        tinyplay_bin=args.tinyplay,
        alsa_lock=args.lock,
        out_path=args.output,
    )
    sys.stdout.write(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
