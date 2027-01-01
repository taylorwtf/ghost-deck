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
import io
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

try:
    from deck.lab.gates import (
        as_finite_number,
        as_positive_int,
        is_strict_true,
    )
    from deck.lab.runtime import (
        LabInstanceLock,
        atomic_write_bytes as _runtime_atomic_write_bytes,
        lab_runtime_path,
        read_regular_file_bytes as _runtime_read_regular_file_bytes,
        write_json_atomic as _runtime_write_json_atomic,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.abspath(__file__))
    if _lab_dir not in sys.path:
        sys.path.insert(0, _lab_dir)
    from gates import (  # type: ignore
        as_finite_number,
        as_positive_int,
        is_strict_true,
    )
    from runtime import (  # type: ignore
        LabInstanceLock,
        atomic_write_bytes as _runtime_atomic_write_bytes,
        lab_runtime_path,
        read_regular_file_bytes as _runtime_read_regular_file_bytes,
        write_json_atomic as _runtime_write_json_atomic,
    )

TINYCAP = "/system/bin/tinycap"
TINYPLAY = "/system/bin/tinyplay"
ALSA_LOCK = "/root/deck/alsa_pcm0c8.lock"
OUT_PATH = str(lab_runtime_path("acoustic_probe", "lab_acoustic.json"))

ALSA_CARD = 0
ALSA_CAPTURE_DEV = 8
DEFAULT_RATES = (48000, 96000)
DEFAULT_CHANNELS = (1, 2)
DEFAULT_BITS = 16
DEFAULT_WINDOW_S = 1.5
MIN_WINDOW_S = 1.0
MAX_WINDOW_S = 2.0
# Default WAV read caps sized for the 2.0 s lab capture window at 96 kHz stereo with headroom
DEFAULT_MAX_WAV_FRAMES = 4 * 96000  # 384,000 frames (4.0 s @ 96 kHz)
DEFAULT_MAX_WAV_BYTES = 2 * 1024 * 1024  # 2 MiB (~5.46 s @ 96 kHz stereo PCM16)
CAPTURE_STARTUP_TIMEOUT_S = 1.0
CAPTURE_STARTUP_POLL_S = 0.01
DEFAULT_CARRIER_HZ = 19000.0
DEFAULT_CHIRP_END_HZ = 21000.0
DEFAULT_SWEEP_S = 0.1
SPEED_OF_SOUND_M_S = 343.0

ANALYSIS_MODE_CW_DOPPLER = "cw_doppler"
ANALYSIS_MODE_FMCW_DECHIRP = "fmcw_dechirp"
FMCW_MIN_SYNC_PEAK_RATIO = 6.0
BLACKMAN_HARRIS_SIDELOBE_FLOOR_DB = -90.0
BLACKMAN_HARRIS_MAINLOBE_HALF_BINS = 4.0
MIN_NOISE_BINS = 4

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


def acquire_alsa_lock_nb(lock_path=ALSA_LOCK, owner_tag="acoustic_probe"):
    """Attempt a non-blocking exclusive flock on ALSA_LOCK via ``LabInstanceLock``.

    Returns an acquired ``LabInstanceLock`` handle on success, or ``None`` if
    another process (e.g. talk_ptt.py) holds the lock or the path is unsafe.
    """
    lock = LabInstanceLock(lock_path, owner_tag=owner_tag)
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


def _wait_capture_ready(
    proc,
    cap_wav,
    startup_timeout_s=CAPTURE_STARTUP_TIMEOUT_S,
    poll_s=CAPTURE_STARTUP_POLL_S,
):
    """Wait briefly for tinycap to initialize before starting the capture window.

    Returns as soon as ``stop_requested()`` is set, ``proc`` exits early,
    ``cap_wav`` becomes non-empty, or a ``<cap_wav>.ready`` marker appears,
    bounded by ``startup_timeout_s`` so hung children still reach teardown.
    """
    if proc is None or startup_timeout_s <= 0.0:
        return
    ready_marker = (cap_wav + ".ready") if cap_wav else None
    deadline = time.monotonic() + float(startup_timeout_s)
    while time.monotonic() < deadline:
        if stop_requested():
            return
        if proc.poll() is not None:
            return
        if cap_wav:
            try:
                if os.path.getsize(cap_wav) > 0:
                    return
            except OSError:
                pass
        if ready_marker and os.path.exists(ready_marker):
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return
        time.sleep(min(poll_s, remaining))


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


def read_wav_pcm16(
    wav_path,
    *,
    max_bytes=DEFAULT_MAX_WAV_BYTES,
    max_frames=DEFAULT_MAX_WAV_FRAMES,
):
    """Read a 16-bit PCM WAV file into per-channel normalized float lists [-1.0, 1.0].

    Loads bounded regular-file bytes via ``read_regular_file_bytes`` (enforcing parent
    ``lstat``, ``O_NOFOLLOW``, ``O_NONBLOCK``, ``S_ISREG``, and ``max_bytes``) and enforces
    ``max_frames`` before reading/unpacking PCM frames.

    Returns dict with sample_rate, channels, sampwidth, n_frames, channel_samples,
    channel_rms, and non_zero_frames; or raises ValueError / wave.Error / OSError.
    """
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0:
        raise ValueError("max_bytes must be a non-negative integer, got %r" % (max_bytes,))
    if isinstance(max_frames, bool) or not isinstance(max_frames, int) or max_frames < 0:
        raise ValueError("max_frames must be a non-negative integer, got %r" % (max_frames,))

    raw_file_bytes = _runtime_read_regular_file_bytes(wav_path, max_bytes=max_bytes)

    with wave.open(io.BytesIO(raw_file_bytes), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        sample_rate = wf.getframerate()
        n_frames = wf.getnframes()
        if sampwidth != 2 or channels < 1 or sample_rate <= 0:
            raise ValueError(
                "unsupported WAV format: ch=%d width=%d rate=%d"
                % (channels, sampwidth, sample_rate)
            )
        if n_frames > max_frames:
            raise ValueError(
                "WAV frame count %d exceeds maximum allowed %d" % (n_frames, max_frames)
            )
        raw = wf.readframes(n_frames)

    actual_frames = len(raw) // (2 * channels)
    if actual_frames > max_frames:
        raise ValueError(
            "WAV frame count %d exceeds maximum allowed %d" % (actual_frames, max_frames)
        )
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


def read_and_validate_wav_pcm16(
    wav_path,
    *,
    expected_rate,
    expected_channels,
    max_bytes=DEFAULT_MAX_WAV_BYTES,
    max_frames=DEFAULT_MAX_WAV_FRAMES,
):
    """Read a 16-bit PCM WAV and enforce exact sample rate, channels, and non-zero PCM.

    Returns ``(pcm, error_detail)``. On validation failure, ``pcm`` still contains the
    parsed WAV dict when the file was readable (or ``None`` on read/parse error), and
    ``error_detail`` describes why validation failed. On success, ``error_detail`` is ``None``.
    """
    try:
        pcm = read_wav_pcm16(wav_path, max_bytes=max_bytes, max_frames=max_frames)
    except Exception as exc:
        return None, "invalid wav output: %s" % exc

    captured_rate = int(pcm["sample_rate"])
    captured_channels = int(pcm["channels"])

    if captured_rate != int(expected_rate):
        return (
            pcm,
            "captured WAV sample rate mismatch: requested %d Hz, got %d Hz"
            % (int(expected_rate), captured_rate),
        )

    if captured_channels != int(expected_channels):
        return (
            pcm,
            "captured WAV channel mismatch: requested %d, got %d"
            % (int(expected_channels), captured_channels),
        )

    if pcm["n_frames"] <= 0 or pcm["non_zero_frames"] <= 0:
        return pcm, "empty or all-zero PCM capture"

    return pcm, None


def run_capture_and_playback_window(
    *,
    cap_cmd,
    cap_wav,
    window_s,
    play_cmd=None,
    require_playback=False,
):
    """Run tinycap (and optional concurrent tinyplay) for a bounded capture window.

    When ``require_playback`` is True, playback status starts as failed
    (``play_ok = False``) until ``tinyplay`` actually spawns while ``tinycap`` is
    still active and exits with code ``0`` or expected ``-signal.SIGTERM``.
    Child processes are always terminated and reaped in ``finally``.
    """
    cap_proc = None
    play_proc = None
    play_spawned = False
    play_ok = not require_playback
    cap_rc = None
    play_rc = None
    try:
        cap_proc = subprocess.Popen(
            cap_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )

        _wait_capture_ready(cap_proc, cap_wav)

        if (
            require_playback
            and play_cmd is not None
            and not stop_requested()
            and cap_proc.poll() is None
        ):
            play_proc = subprocess.Popen(
                play_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            play_spawned = True

        if not stop_requested() and cap_proc.poll() is None:
            deadline = time.monotonic() + float(window_s)
            while time.monotonic() < deadline:
                if stop_requested():
                    break
                if cap_proc.poll() is not None:
                    break
                if play_proc is not None:
                    play_poll = play_proc.poll()
                    if play_poll is not None and play_poll != 0:
                        break
                time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))

        cap_rc = _stop_child(cap_proc, prefer_sigint=True, sigint_timeout=3.0)
        cap_proc = None

        if play_proc is not None:
            play_terminated_by_us = play_proc.poll() is None
            play_rc = _stop_child(play_proc, prefer_sigint=False)
            play_proc = None
            play_ok = (play_rc == 0) or (
                play_terminated_by_us and play_rc == -signal.SIGTERM
            )

        return {
            "capture_returncode": cap_rc,
            "clean_sigint_exit": cap_rc == 0,
            "play_returncode": play_rc,
            "play_spawned": play_spawned,
            "play_ok": play_ok,
            "stopped": stop_requested(),
        }
    finally:
        _stop_child(play_proc, prefer_sigint=False)
        _stop_child(cap_proc, prefer_sigint=True, sigint_timeout=2.0)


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


def _next_power_of_two(n):
    p = 1
    while p < n:
        p <<= 1
    return p


def _ifft_radix2(buf):
    """Compute inverse radix-2 FFT using _fft_radix2 without mutating caller expectations."""
    n = len(buf)
    if n <= 1:
        return list(buf)
    conj = [c.conjugate() for c in buf]
    _fft_radix2(conj)
    inv_n = 1.0 / float(n)
    return [c.conjugate() * inv_n for c in conj]


def _default_fft_size(sample_rate):
    """Default power-of-2 FFT size giving ~2.93 Hz bin width at 48 kHz and 96 kHz."""
    return 32768 if sample_rate >= 80000 else 16384


def _choose_fft_size(sample_rate, n_samples, target_fft_size=None):
    """Choose a power-of-2 FFT size targeting ~2.93 Hz bin width (16384@48k, 32768@96k)."""
    if target_fft_size is not None:
        target = int(target_fft_size)
        if target <= 0 or (target & (target - 1)) != 0:
            raise ValueError("target_fft_size must be a positive power of 2")
    else:
        target = _default_fft_size(sample_rate)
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


def _blackman_harris_window(n):
    """4-term minimum Blackman-Harris periodic window (>92 dB sidelobe suppression)."""
    if n <= 1:
        return [1.0] * max(0, n)
    a0 = 0.35875
    a1 = 0.48829
    a2 = 0.14128
    a3 = 0.01168
    two_pi_over_n = 2.0 * math.pi / float(n)
    return [
        a0
        - a1 * math.cos(two_pi_over_n * i)
        + a2 * math.cos(2.0 * two_pi_over_n * i)
        - a3 * math.cos(3.0 * two_pi_over_n * i)
        for i in range(n)
    ]


def _hann_window(n):
    """Periodic Hann window."""
    if n <= 1:
        return [1.0] * max(0, n)
    two_pi_over_n = 2.0 * math.pi / float(n)
    return [0.5 * (1.0 - math.cos(two_pi_over_n * i)) for i in range(n)]


def align_carrier_to_fft_bin(carrier_hz, sample_rate, fft_size=None):
    """Snap a target CW carrier frequency to the nearest FFT bin center."""
    n_fft = int(fft_size) if fft_size else _default_fft_size(sample_rate)
    if n_fft < 4 or (n_fft & (n_fft - 1)) != 0:
        raise ValueError("fft_size must be a power of 2 >= 4")
    df = float(sample_rate) / float(n_fft)
    bin_idx = max(1, min(n_fft // 2 - 1, int(round(float(carrier_hz) / df))))
    return bin_idx * df


def compute_psd(
    samples,
    sample_rate,
    max_frames=4,
    target_fft_size=None,
    window="blackman-harris",
):
    """Compute Welch-averaged one-sided power spectral density.

    Applies a 4-term Blackman-Harris window by default with 16384-point (48 kHz)
    or 32768-point (96 kHz) resolution so carrier sidelobes at >= 20 Hz drop > 90 dB
    below the carrier peak.

    Returns (freqs_hz, power_bins, fft_size, frames_averaged).
    """
    n_samples = len(samples)
    if n_samples < 64:
        return [], [], 0, 0

    n_fft = _choose_fft_size(sample_rate, n_samples, target_fft_size=target_fft_size)
    if n_fft < 64:
        return [], [], 0, 0

    if window == "blackman-harris":
        win = _blackman_harris_window(n_fft)
    elif window == "hann":
        win = _hann_window(n_fft)
    else:
        raise ValueError("unsupported window: %s" % window)
    win_norm = sum(w * w for w in win)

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
        buf = [complex(samples[st + i] * win[i], 0.0) for i in range(n_fft)]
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


def _finite_float(value):
    """Return float(value) if value is a finite real number (excluding bool), else None."""
    return as_finite_number(value)


def compute_adjacent_noise_floor(
    freqs,
    psd,
    center_hz,
    sample_rate,
    n_fft,
    noise_inner_hz,
    noise_outer_hz,
    min_noise_bins=MIN_NOISE_BINS,
    eps=1e-20,
):
    """Estimate median PSD noise floor in adjacent bands around ``center_hz``.

    Enforces finite ordered noise bounds (0 < noise_inner_hz < noise_outer_hz),
    Blackman-Harris mainlobe clearance (mainlobe_half_bw_hz < noise_inner_hz),
    and a minimum of ``min_noise_bins`` bins in the noise bands.

    Returns ``(noise_floor_power, noise_bin_count)`` or ``None`` if validation fails.
    """
    inner = _finite_float(noise_inner_hz)
    outer = _finite_float(noise_outer_hz)
    center = _finite_float(center_hz)
    fs = _finite_float(sample_rate)
    if (
        inner is None
        or outer is None
        or center is None
        or fs is None
        or inner <= 0.0
        or outer <= inner
        or fs <= 0.0
    ):
        return None

    if not freqs or len(freqs) != len(psd) or n_fft <= 0:
        return None

    df = fs / float(n_fft)
    nyquist = fs / 2.0
    mainlobe_half_bw_hz = BLACKMAN_HARRIS_MAINLOBE_HALF_BINS * df
    if mainlobe_half_bw_hz >= inner:
        return None

    noise_lo_1 = max(df, center - outer)
    noise_hi_1 = max(df, center - inner)
    noise_lo_2 = center + inner
    noise_hi_2 = min(nyquist - df, center + outer)

    noise_powers = [
        psd[i]
        for i, f in enumerate(freqs)
        if (noise_lo_1 <= f <= noise_hi_1) or (noise_lo_2 <= f <= noise_hi_2)
    ]
    if len(noise_powers) < min_noise_bins:
        return None

    noise_floor_power = max(_median(noise_powers), eps)
    return noise_floor_power, len(noise_powers)


def _goertzel_power(block, coeff):
    """Return unnormalized narrowband power |X(w)|^2 for a sample block."""
    s_prev = 0.0
    s_prev2 = 0.0
    for x in block:
        s = x + coeff * s_prev - s_prev2
        s_prev2 = s_prev
        s_prev = s
    power = s_prev * s_prev + s_prev2 * s_prev2 - coeff * s_prev * s_prev2
    return power if power > 0.0 else 0.0


def _local_plateau_ref(window, ambient_mean, eps):
    """Estimate the local active carrier power plateau over a short block window."""
    if not window:
        return 0.0
    floor = max(ambient_mean, eps)
    active = [p for p in window if p >= floor]
    return _median(active) if active else _median(window)


def _isolate_cw_steady_state(
    samples,
    sample_rate,
    carrier_hz,
    block_s=0.02,
    guard_blocks=2,
    smooth_blocks=5,
    max_gap_blocks=6,
):
    """Slice a CW capture to its steady-state playback window before PSD analysis.

    Computes narrowband carrier power at ``carrier_hz`` in short 20 ms blocks via a
    Goertzel recurrence, smooths block powers with a boundary-truncated centered
    moving average of ``smooth_blocks`` blocks, and tests each smoothed block against
    an unbiased ambient mean noise threshold. Contiguous active runs separated by at
    most ``max_gap_blocks`` (120 ms) are bridged so multipath fading nulls and
    mid-capture AGC steps do not split the playback window. When an interior onset or
    offset (or a short silent edge pre-roll/post-roll) is present, trims inward using
    a 15-block local active plateau (0.35 * local_ref) plus ``guard_blocks`` (40 ms).
    When the capture is active continuously from sample 0 to end without silent edge
    blocks, edge trimming is skipped so all frames stay intact. Returns ``None`` if no
    smoothed block exceeds the noise threshold or fewer than 64 steady-state samples
    remain.
    """
    n_samples = len(samples)
    if n_samples < 64 or sample_rate <= 0:
        return None
    nyquist = sample_rate / 2.0
    if carrier_hz <= 0 or carrier_hz >= nyquist:
        return None

    block_len = max(16, int(round(float(sample_rate) * block_s)))
    n_blocks = n_samples // block_len
    if n_blocks < 1:
        return None

    guard_blocks = max(0, int(guard_blocks))
    smooth_blocks = max(1, int(smooth_blocks))
    max_gap_blocks = max(0, int(max_gap_blocks))

    carrier_coeff = 2.0 * math.cos(
        2.0 * math.pi * float(carrier_hz) / float(sample_rate)
    )
    # 500 Hz offsets are exact integer multiples of 1 / 0.02 s (50 Hz), placing
    # ambient noise probes on spectral nulls of a 20 ms rectangular block.
    noise_coeffs = [
        2.0 * math.cos(2.0 * math.pi * f / float(sample_rate))
        for f in (carrier_hz - 500.0, carrier_hz + 500.0)
        if 100.0 <= f <= nyquist - 100.0
    ]

    carrier_powers = []
    noise_powers = []
    for b in range(n_blocks):
        st = b * block_len
        block = samples[st : st + block_len]
        carrier_powers.append(_goertzel_power(block, carrier_coeff))
        for nc in noise_coeffs:
            noise_powers.append(_goertzel_power(block, nc))

    eps = 1e-20
    ambient_median = _median(noise_powers) if noise_powers else 0.0
    # Single-bin Goertzel power under complex Gaussian noise is exponential,
    # where median = mean * ln(2).
    ambient_mean = ambient_median / math.log(2.0) if ambient_median > 0.0 else 0.0

    prefix = [0.0] * (n_blocks + 1)
    acc = 0.0
    for idx, p in enumerate(carrier_powers):
        acc += p
        prefix[idx + 1] = acc

    left_rad = smooth_blocks // 2
    right_rad = smooth_blocks - 1 - left_rad
    runs = []
    cur_start = -1
    for idx in range(n_blocks):
        lo = idx - left_rad
        if lo < 0:
            lo = 0
        hi = idx + right_rad + 1
        if hi > n_blocks:
            hi = n_blocks
        w = hi - lo
        avg_power = (prefix[hi] - prefix[lo]) / float(w)
        thresh = max((1.0 + 4.0 / math.sqrt(float(w))) * ambient_mean, eps)
        if avg_power >= thresh:
            if cur_start < 0:
                cur_start = idx
        elif cur_start >= 0:
            runs.append((cur_start, idx))
            cur_start = -1
    if cur_start >= 0:
        runs.append((cur_start, n_blocks))

    if not runs:
        return None

    merged = [runs[0]]
    for r_start, r_end in runs[1:]:
        prev_start, prev_end = merged[-1]
        if (r_start - prev_end) <= max_gap_blocks:
            merged[-1] = (prev_start, r_end)
        else:
            merged.append((r_start, r_end))

    best_start, best_end = merged[0]
    for s, e in merged[1:]:
        if (e - s) > (best_end - best_start):
            best_start = s
            best_end = e

    single_noise_threshold = max(6.0 * ambient_median, eps)
    plateau_blocks = 15
    leading_ref = _local_plateau_ref(
        carrier_powers[best_start : min(best_end, best_start + plateau_blocks)],
        ambient_mean,
        eps,
    )
    trailing_ref = _local_plateau_ref(
        carrier_powers[max(best_start, best_end - plateau_blocks) : best_end],
        ambient_mean,
        eps,
    )

    # Catch short 20-40 ms silent pre-roll/post-roll masked by the boundary
    # smoothing window on strong captures without disturbing continuous moderate-SNR
    # captures.
    has_edge_preroll = (
        best_start == 0
        and carrier_powers[0] < single_noise_threshold
        and leading_ref >= 10.0 * single_noise_threshold
    )
    has_edge_postroll = (
        best_end == n_blocks
        and carrier_powers[n_blocks - 1] < single_noise_threshold
        and trailing_ref >= 10.0 * single_noise_threshold
    )

    need_start_trim = best_start > 0 or has_edge_preroll
    need_end_trim = best_end < n_blocks or has_edge_postroll

    if not need_start_trim and not need_end_trim:
        return samples

    if need_start_trim:
        onset_thresh = max(0.35 * leading_ref, eps)
        onset_idx = best_start
        while onset_idx < best_end and carrier_powers[onset_idx] < onset_thresh:
            onset_idx += 1
        trim_start = onset_idx + guard_blocks
    else:
        trim_start = 0

    if need_end_trim:
        offset_thresh = max(0.35 * trailing_ref, eps)
        offset_idx = best_end
        while offset_idx > trim_start and carrier_powers[offset_idx - 1] < offset_thresh:
            offset_idx -= 1
        trim_end = offset_idx - guard_blocks
    else:
        trim_end = n_blocks

    if trim_end <= trim_start:
        return None

    start_sample = trim_start * block_len
    end_sample = n_samples if not need_end_trim else trim_end * block_len
    if end_sample - start_sample < 64:
        return None

    return samples[start_sample:end_sample]


def analyze_spectrum(
    samples,
    sample_rate,
    carrier_hz=DEFAULT_CARRIER_HZ,
    doppler_min_hz=20.0,
    doppler_max_hz=200.0,
    noise_inner_hz=250.0,
    noise_outer_hz=1000.0,
    isolate_steady_state=False,
):
    """Measure carrier bin energy vs adjacent noise floor and +/-20..200 Hz Doppler sidebands.

    Returns a dictionary of spectral metrics or None if Nyquist / sample count is insufficient.
    """
    nyquist = sample_rate / 2.0
    if carrier_hz <= 0 or carrier_hz >= nyquist - doppler_min_hz:
        return None

    if isolate_steady_state:
        samples = _isolate_cw_steady_state(samples, sample_rate, carrier_hz)
        if samples is None:
            return None

    freqs, psd, n_fft, n_avg = compute_psd(samples, sample_rate)
    if not freqs:
        return None

    df = float(sample_rate) / float(n_fft)
    mainlobe_half_bw_hz = BLACKMAN_HARRIS_MAINLOBE_HALF_BINS * df
    doppler_resolved = mainlobe_half_bw_hz < doppler_min_hz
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

    eps = 1e-20
    noise_est = compute_adjacent_noise_floor(
        freqs,
        psd,
        carrier_hz,
        sample_rate,
        n_fft,
        noise_inner_hz,
        noise_outer_hz,
        eps=eps,
    )
    if noise_est is None:
        return None
    noise_floor_power, _noise_bins = noise_est
    # Respect the 4-term Blackman-Harris sidelobe dynamic range ceiling (-90 dB vs carrier)
    # so noiseless 16-bit quantization/window sidelobes cannot fabricate Doppler detections.
    sidelobe_floor_power = carrier_peak_power * (
        10.0 ** (BLACKMAN_HARRIS_SIDELOBE_FLOOR_DB / 10.0)
    )
    doppler_floor_power = max(noise_floor_power, sidelobe_floor_power)

    snr_db = 10.0 * math.log10(max(carrier_peak_power, eps) / noise_floor_power)

    def _sideband_stats(bin_indices):
        if not doppler_resolved or not bin_indices:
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
        sb_snr = 10.0 * math.log10(max(pk_pow, eps) / doppler_floor_power)
        return {
            "peak_hz": round(pk_hz, 2),
            "shift_hz": round(pk_hz - carrier_hz, 2),
            "peak_power": pk_pow,
            "band_energy": energy,
            "peak_snr_db": round(sb_snr, 2),
        }

    lower = _sideband_stats(lower_bins)
    upper = _sideband_stats(upper_bins)

    if not doppler_resolved:
        dom_shift = None
        dom_snr = None
        asymmetry_db = None
    else:
        if upper["peak_power"] >= lower["peak_power"]:
            dom_shift = upper["shift_hz"]
            dom_snr = upper["peak_snr_db"]
        else:
            dom_shift = lower["shift_hz"]
            dom_snr = lower["peak_snr_db"]

        asymmetry_db = round(
            10.0
            * math.log10(
                max(upper["band_energy"], eps) / max(lower["band_energy"], eps)
            ),
            2,
        )

    return {
        "analysis_mode": ANALYSIS_MODE_CW_DOPPLER,
        "window": "blackman-harris",
        "fft_size": n_fft,
        "frames_averaged": n_avg,
        "bin_width_hz": round(df, 3),
        "carrier_target_hz": carrier_hz,
        "carrier_bin_index": carrier_peak_idx,
        "carrier_peak_hz": round(carrier_peak_hz, 2),
        "carrier_peak_power": carrier_peak_power,
        "noise_floor_power": noise_floor_power,
        "snr_db": round(snr_db, 2),
        "doppler_band_hz": [doppler_min_hz, doppler_max_hz],
        "doppler_resolved": doppler_resolved,
        "doppler": {
            "lower": lower,
            "upper": upper,
            "dominant_shift_hz": dom_shift,
            "dominant_snr_db": dom_snr,
            "asymmetry_db": asymmetry_db,
        },
    }


def _find_chirp_sync_offset(samples, sweep_frames, ref_exp):
    """Synchronize captured audio to the linear chirp period via FFT cross-correlation.

    Returns (sync_offset_samples, sync_peak_ratio).
    """
    n_samples = len(samples)
    n_full = n_samples // sweep_frames
    if n_full < 1:
        return 0, 0.0

    # Fold complete sweeps coherently to boost SNR against AWGN while keeping O(L log L) cost
    folded = [0.0] * sweep_frames
    for m in range(n_full):
        base = m * sweep_frames
        for i in range(sweep_frames):
            folded[i] += samples[base + i]
    inv_m = 1.0 / float(n_full)
    folded = [v * inv_m for v in folded]

    n_corr = _next_power_of_two(3 * sweep_frames)
    r_buf = [0j] * n_corr
    for i in range(sweep_frames):
        r_buf[i] = ref_exp[i]
    _fft_radix2(r_buf)
    r_conj = [c.conjugate() for c in r_buf]

    def _correlate_period(period_samples):
        x_buf = [0j] * n_corr
        for i in range(sweep_frames):
            v = complex(period_samples[i], 0.0)
            x_buf[i] = v
            x_buf[sweep_frames + i] = v
        _fft_radix2(x_buf)
        prod = [x_buf[i] * r_conj[i] for i in range(n_corr)]
        corr = _ifft_radix2(prod)
        mags = [abs(corr[i]) for i in range(sweep_frames)]
        best_lag = max(range(sweep_frames), key=lambda i: mags[i])
        med_mag = max(_median(mags), 1e-20)
        return best_lag, mags[best_lag] / med_mag

    best_lag, peak_ratio = _correlate_period(folded)
    # Fallback to highest-energy single-sweep correlation if coherent folding
    # had weak stationary direct path or was diluted by pre-roll silence/noise
    if peak_ratio < FMCW_MIN_SYNC_PEAK_RATIO and n_full > 1:
        best_period = 0
        best_energy = -1.0
        for m in range(n_full):
            base = m * sweep_frames
            energy = 0.0
            for i in range(sweep_frames):
                v = samples[base + i]
                energy += v * v
            if energy > best_energy:
                best_energy = energy
                best_period = m
        if best_energy > 0.0:
            base = best_period * sweep_frames
            single_lag, single_ratio = _correlate_period(
                samples[base : base + sweep_frames]
            )
            if single_ratio > peak_ratio:
                best_lag, peak_ratio = single_lag, single_ratio
    return best_lag, peak_ratio


def _inband_segment_energy(dechirped, start, end, block_win, inv_win_sum_sq):
    """Average squared magnitude of 50%-overlapping Hann-windowed baseband blocks."""
    seg_len = end - start
    if seg_len <= 0:
        return 0.0
    block_len = len(block_win)
    if block_len <= 1 or seg_len < block_len:
        total = 0.0
        for i in range(start, end):
            c = dechirped[i]
            total += c.real * c.real + c.imag * c.imag
        return total / float(seg_len)

    hop = max(1, block_len // 2)
    last_start = end - block_len
    total_pow = 0.0
    n_blocks = 0
    pos = start
    while pos <= last_start:
        acc_re = 0.0
        acc_im = 0.0
        for j in range(block_len):
            w = block_win[j]
            c = dechirped[pos + j]
            acc_re += c.real * w
            acc_im += c.imag * w
        total_pow += (acc_re * acc_re + acc_im * acc_im) * inv_win_sum_sq
        n_blocks += 1
        if pos == last_start:
            break
        pos += hop
        if pos > last_start:
            pos = last_start
    return total_pow / float(n_blocks)


def _coherent_segment_power(
    dechirped, start, end, seg_win, seg_win_norm, freq_hz, sample_rate
):
    """Windowed single-bin DFT power at freq_hz over [start, end), normalized by seg_win_norm.

    Dividing by sum(w^2) gives white-noise expectation equal to the full-sweep
    FFT noise_floor_m while preserving coherent integration gain across the edge.
    """
    seg_len = end - start
    if seg_len <= 0:
        return 0.0
    if seg_len < 2 or len(seg_win) < seg_len or seg_win_norm <= 0.0:
        total = 0.0
        for i in range(start, end):
            c = dechirped[i]
            total += c.real * c.real + c.imag * c.imag
        return total / float(seg_len)

    omega = 2.0 * math.pi * float(freq_hz) / float(sample_rate)
    acc_re = 0.0
    acc_im = 0.0
    for j in range(seg_len):
        w = seg_win[j]
        c = dechirped[start + j]
        theta = omega * j
        cos_t = math.cos(theta)
        sin_t = math.sin(theta)
        acc_re += w * (c.real * cos_t + c.imag * sin_t)
        acc_im += w * (c.imag * cos_t - c.real * sin_t)
    return (acc_re * acc_re + acc_im * acc_im) / float(seg_win_norm)


def analyze_fmcw(
    samples,
    sample_rate,
    freq_start_hz=DEFAULT_CARRIER_HZ,
    freq_end_hz=DEFAULT_CHIRP_END_HZ,
    sweep_s=DEFAULT_SWEEP_S,
    beat_min_hz=15.0,
    beat_max_hz=1000.0,
    noise_lo_hz=1200.0,
    noise_hi_hz=3000.0,
    max_sweeps=12,
):
    """Synchronize, dechirp, and clutter-subtract linear FMCW sweeps in pure Python.

    Mixes each aligned sweep against the complex analytic reference chirp, computes
    Blackman-Harris windowed range-FFT spectra via _fft_radix2, and subtracts the
    coherent mean stationary clutter profile across sweeps to measure beat SNR and
    inter-sweep motion contrast.
    """
    nyquist = sample_rate / 2.0
    f0 = float(freq_start_hz)
    f1 = float(freq_end_hz)
    bw = f1 - f0
    if f0 <= 0.0 or bw <= 0.0 or f1 >= nyquist or sweep_s <= 0.0:
        return None

    sweep_frames = max(1, int(round(sample_rate * float(sweep_s))))
    if len(samples) < sweep_frames or sweep_frames < 64:
        return None

    t_sweep = sweep_frames / float(sample_rate)
    k_slope = bw / t_sweep

    # Analytic reference chirp exp(+j * phase(t)) places delayed echoes at +f_beat = +K*tau
    ref_exp = []
    for i in range(sweep_frames):
        t = i / float(sample_rate)
        phase = 2.0 * math.pi * (f0 * t + 0.5 * k_slope * t * t)
        ref_exp.append(complex(math.cos(phase), math.sin(phase)))

    sync_offset, sync_peak_ratio = _find_chirp_sync_offset(
        samples, sweep_frames, ref_exp
    )
    available_sweeps = (len(samples) - sync_offset) // sweep_frames
    if available_sweeps < 1:
        sync_offset = 0
        sync_peak_ratio = 0.0
        available_sweeps = len(samples) // sweep_frames
    max_sweeps_limit = max(1, int(max_sweeps))

    win = _blackman_harris_window(sweep_frames)
    win_norm = sum(w * w for w in win)
    n_fft = _next_power_of_two(sweep_frames)
    df = float(sample_rate) / float(n_fft)

    upper_freq = min(nyquist - df, max(noise_hi_hz, beat_max_hz) + 200.0)
    max_bin = min(n_fft // 2, int(math.ceil(upper_freq / df)) + 1)
    if max_bin < 8:
        return None

    freqs = [k * df for k in range(max_bin)]
    beat_bins = [k for k, f in enumerate(freqs) if 0.0 <= f <= beat_max_hz]
    noise_bins = [k for k, f in enumerate(freqs) if noise_lo_hz <= f <= noise_hi_hz]
    if not beat_bins or not noise_bins:
        return None

    eps = 1e-20
    edge_len = max(1, sweep_frames // 8)
    block_len = min(
        edge_len,
        max(1, int(round(float(sample_rate) / (2.0 * max(float(beat_max_hz), 250.0))))),
    )
    block_win = _hann_window(block_len)
    block_win_sum = sum(block_win)
    inv_block_win_sum_sq = 1.0 / (block_win_sum * block_win_sum)
    edge_win = _hann_window(edge_len)
    edge_win_norm = sum(w * w for w in edge_win)

    all_specs = []
    sweep_beat_pow = []
    sweep_beat_snr_db = []
    sweep_lead_ratio = []
    sweep_trail_ratio = []
    sweep_lead_coh_pow = []
    sweep_trail_coh_pow = []
    sweep_noise_floor = []
    for m in range(available_sweeps):
        st = sync_offset + m * sweep_frames
        dechirped = [samples[st + i] * ref_exp[i] for i in range(sweep_frames)]
        buf = [0j] * n_fft
        for i in range(sweep_frames):
            buf[i] = dechirped[i] * win[i]
        _fft_radix2(buf)
        sp = buf[:max_bin]
        all_specs.append(sp)

        beat_pk_k_m = max(
            beat_bins,
            key=lambda k: sp[k].real * sp[k].real + sp[k].imag * sp[k].imag,
        )
        beat_pow_m = (
            sp[beat_pk_k_m].real * sp[beat_pk_k_m].real
            + sp[beat_pk_k_m].imag * sp[beat_pk_k_m].imag
        ) / win_norm
        beat_hz_m = freqs[beat_pk_k_m]
        noise_floor_m = max(
            sum(
                (sp[k].real * sp[k].real + sp[k].imag * sp[k].imag) / win_norm
                for k in noise_bins
            )
            / float(len(noise_bins)),
            eps,
        )
        sweep_beat_pow.append(beat_pow_m)
        sweep_beat_snr_db.append(
            10.0 * math.log10(max(beat_pow_m, eps) / noise_floor_m)
        )
        lead_e = _inband_segment_energy(
            dechirped, 0, edge_len, block_win, inv_block_win_sum_sq
        )
        interior_e = _inband_segment_energy(
            dechirped, edge_len, sweep_frames - edge_len, block_win, inv_block_win_sum_sq
        )
        trail_e = _inband_segment_energy(
            dechirped, sweep_frames - edge_len, sweep_frames, block_win, inv_block_win_sum_sq
        )
        lead_coh_pow = _coherent_segment_power(
            dechirped, 0, edge_len, edge_win, edge_win_norm, beat_hz_m, sample_rate
        )
        trail_coh_pow = _coherent_segment_power(
            dechirped,
            sweep_frames - edge_len,
            sweep_frames,
            edge_win,
            edge_win_norm,
            beat_hz_m,
            sample_rate,
        )
        sweep_lead_coh_pow.append(lead_coh_pow)
        sweep_trail_coh_pow.append(trail_coh_pow)
        sweep_noise_floor.append(noise_floor_m)
        if interior_e > eps:
            sweep_lead_ratio.append(lead_e / interior_e)
            sweep_trail_ratio.append(trail_e / interior_e)
        else:
            sweep_lead_ratio.append(0.0)
            sweep_trail_ratio.append(0.0)

    # Isolate the longest contiguous run of complete active sweeps using per-sweep
    # beat SNR, in-band dechirped edge-to-interior ratios compared against the
    # cross-sweep median ratio, and a noise-referenced coherent edge power floor.
    # Comparing gain-invariant in-band ratios against the median and checking
    # coherent beat-frequency edge power against each sweep's FFT noise floor
    # preserves complete sweeps under steep ultrasonic transducer/codec roll-off,
    # moderate beat SNR, low-frequency ambient audio, and AGC gain steps while
    # still excluding pre-roll, trailing silence, partial boundary sweeps, and
    # truncated/noise-only sweeps. Fall back to the original slice when no sweep
    # exceeds the noise floor.
    active_sweep_min_snr_db = 10.0
    edge_steady_ratio = 0.5
    edge_min_snr = 2.5

    chirp_synced = bool(sync_peak_ratio >= FMCW_MIN_SYNC_PEAK_RATIO)

    if chirp_synced and max(sweep_beat_snr_db) >= active_sweep_min_snr_db:
        strong_indices = [
            m
            for m in range(available_sweeps)
            if sweep_beat_snr_db[m] >= active_sweep_min_snr_db
        ]
        peak_m = max(strong_indices, key=lambda m: sweep_beat_pow[m])
        ref_lead_r = _median([sweep_lead_ratio[m] for m in strong_indices])
        ref_trail_r = _median([sweep_trail_ratio[m] for m in strong_indices])
        lead_thresh = ref_lead_r * edge_steady_ratio
        trail_thresh = ref_trail_r * edge_steady_ratio

        is_active = [False] * available_sweeps
        for m in strong_indices:
            edge_floor_m = edge_min_snr * sweep_noise_floor[m]
            lead_ok = (
                sweep_lead_ratio[m] >= lead_thresh
                and sweep_lead_coh_pow[m] >= edge_floor_m
            )
            trail_ok = (
                sweep_trail_ratio[m] >= trail_thresh
                and sweep_trail_coh_pow[m] >= edge_floor_m
            )
            if lead_ok and trail_ok:
                is_active[m] = True

        best_start = 0
        best_len = 0
        best_energy = -1.0
        cur_start = 0
        cur_len = 0
        cur_energy = 0.0
        for m in range(available_sweeps):
            if is_active[m]:
                if cur_len == 0:
                    cur_start = m
                cur_len += 1
                cur_energy += sweep_beat_pow[m]
                if cur_len > best_len or (
                    cur_len == best_len and cur_energy > best_energy
                ):
                    best_start = cur_start
                    best_len = cur_len
                    best_energy = cur_energy
            else:
                cur_len = 0
                cur_energy = 0.0

        if best_len > 0:
            run_start = best_start
            n_sweeps = min(best_len, max_sweeps_limit)
        else:
            run_start = peak_m
            n_sweeps = 1
        sync_offset = sync_offset + run_start * sweep_frames
        sweep_specs = all_specs[run_start : run_start + n_sweeps]
    else:
        n_sweeps = min(available_sweeps, max_sweeps_limit)
        sweep_specs = all_specs[:n_sweeps]

    inv_m = 1.0 / float(n_sweeps)
    raw_psd = [0.0] * max_bin
    for sp in sweep_specs:
        for k in range(max_bin):
            c = sp[k]
            raw_psd[k] += (c.real * c.real + c.imag * c.imag) / win_norm * inv_m

    raw_noise_floor = max(_median([raw_psd[k] for k in noise_bins]), eps)
    beat_pk_k = max(beat_bins, key=lambda k: raw_psd[k])
    beat_pk_hz = freqs[beat_pk_k]
    beat_pk_pow = raw_psd[beat_pk_k]
    beat_snr_db = 10.0 * math.log10(max(beat_pk_pow, eps) / raw_noise_floor)
    beat_range_m = (beat_pk_hz * SPEED_OF_SOUND_M_S) / (2.0 * k_slope)

    motion_pk_hz = None
    motion_range_m = None
    motion_contrast_db = None
    motion_peak_power = 0.0
    motion_noise_floor = None

    if chirp_synced and n_sweeps >= 2:
        # Normalize each active sweep's complex spectrum by its own RMS amplitude
        # before clutter subtraction so scalar gain changes (e.g., Android AGC
        # steps) do not create false stationary clutter residuals.
        norm_specs = []
        for sp in sweep_specs:
            spec_rms = math.sqrt(
                sum(c.real * c.real + c.imag * c.imag for c in sp) / float(max_bin)
            )
            if spec_rms > eps:
                inv_rms = 1.0 / spec_rms
                norm_specs.append([c * inv_rms for c in sp])
            else:
                norm_specs.append(list(sp))

        norm_mean_spec = [0j] * max_bin
        norm_raw_psd = [0.0] * max_bin
        for sp in norm_specs:
            for k in range(max_bin):
                c = sp[k]
                norm_mean_spec[k] += c
                norm_raw_psd[k] += (
                    (c.real * c.real + c.imag * c.imag) / win_norm * inv_m
                )
        norm_mean_spec = [c * inv_m for c in norm_mean_spec]
        norm_beat_pk_pow = max(norm_raw_psd[k] for k in beat_bins)

        inv_var = 1.0 / float(n_sweeps - 1)
        mot_psd = [0.0] * max_bin
        for sp in norm_specs:
            for k in range(max_bin):
                d = sp[k] - norm_mean_spec[k]
                mot_psd[k] += (d.real * d.real + d.imag * d.imag) / win_norm * inv_var

        mot_bins = [
            k for k, f in enumerate(freqs) if beat_min_hz <= f <= beat_max_hz
        ]
        if mot_bins:
            sidelobe_floor = norm_beat_pk_pow * (
                10.0 ** (BLACKMAN_HARRIS_SIDELOBE_FLOOR_DB / 10.0)
            )
            motion_noise_floor = max(
                _median([mot_psd[k] for k in noise_bins]), sidelobe_floor, eps
            )
            mot_pk_k = max(mot_bins, key=lambda k: mot_psd[k])
            motion_pk_hz = round(freqs[mot_pk_k], 2)
            motion_peak_power = mot_psd[mot_pk_k]
            motion_range_m = round(
                (freqs[mot_pk_k] * SPEED_OF_SOUND_M_S) / (2.0 * k_slope), 3
            )
            motion_contrast_db = round(
                10.0 * math.log10(max(motion_peak_power, eps) / motion_noise_floor), 2
            )

    return {
        "analysis_mode": ANALYSIS_MODE_FMCW_DECHIRP,
        "window": "blackman-harris",
        "fft_size": n_fft,
        "bin_width_hz": round(df, 3),
        "freq_start_hz": f0,
        "freq_end_hz": f1,
        "bandwidth_hz": bw,
        "sweep_s": round(t_sweep, 6),
        "sweep_frames": sweep_frames,
        "sweeps_analyzed": n_sweeps,
        "sync_offset_samples": sync_offset,
        "sync_offset_s": round(sync_offset / float(sample_rate), 6),
        "sync_peak_ratio": round(sync_peak_ratio, 2),
        "chirp_synced": chirp_synced,
        "beat_band_hz": [beat_min_hz, beat_max_hz],
        "beat_peak_hz": round(beat_pk_hz, 2),
        "beat_range_m": round(beat_range_m, 3),
        "beat_peak_power": beat_pk_pow,
        "noise_floor_power": raw_noise_floor,
        "beat_snr_db": round(beat_snr_db, 2),
        "motion_peak_hz": motion_pk_hz,
        "motion_range_m": motion_range_m,
        "motion_peak_power": motion_peak_power,
        "motion_noise_floor_power": motion_noise_floor,
        "motion_contrast_db": motion_contrast_db,
    }


def generate_stimulus_wav(
    wav_path,
    sample_rate=48000,
    duration_s=1.5,
    waveform="sine",
    freq_start_hz=DEFAULT_CARRIER_HZ,
    freq_end_hz=DEFAULT_CHIRP_END_HZ,
    amplitude=0.4,
    sweep_s=DEFAULT_SWEEP_S,
    align_to_fft_bin=False,
    fft_size=None,
):
    """Generate a local 16-bit mono stimulus WAV for optional active tinyplay transmission."""
    for name, val in (
        ("sample_rate", sample_rate),
        ("duration_s", duration_s),
        ("freq_start_hz", freq_start_hz),
        ("freq_end_hz", freq_end_hz),
        ("amplitude", amplitude),
        ("sweep_s", sweep_s),
    ):
        if isinstance(val, bool) or not math.isfinite(float(val)):
            raise ValueError("%s must be a finite number, got %r" % (name, val))
    sr = int(sample_rate)
    if sr <= 0:
        raise ValueError("sample_rate must be > 0, got %r" % (sample_rate,))
    n_frames = max(1, int(round(sr * float(duration_s))))
    amp = max(0.0, min(0.95, float(amplitude)))
    scale = 32767.0 * amp

    samples = []
    if waveform == "sine":
        freq = (
            align_carrier_to_fft_bin(freq_start_hz, sr, fft_size=fft_size)
            if align_to_fft_bin
            else float(freq_start_hz)
        )
        w = 2.0 * math.pi * freq / float(sr)
        for i in range(n_frames):
            samples.append(int(round(scale * math.sin(w * i))))
    elif waveform == "fmcw":
        sweep_frames = max(1, int(round(sr * float(sweep_s))))
        f0 = float(freq_start_hz)
        bw = float(freq_end_hz) - f0
        t_sweep = sweep_frames / float(sr)
        k = bw / t_sweep
        for i in range(n_frames):
            t = (i % sweep_frames) / float(sr)
            phase = 2.0 * math.pi * (f0 * t + 0.5 * k * t * t)
            samples.append(int(round(scale * math.sin(phase))))
    else:
        raise ValueError("unsupported stimulus waveform: %s" % waveform)

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(struct.pack("<%dh" % len(samples), *samples))
    _runtime_atomic_write_bytes(wav_path, buf.getvalue())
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
        "captured_sample_rate_hz": None,
        "channels": int(channels),
        "captured_channels": None,
        "bits": DEFAULT_BITS,
        "window_s": window_s,
        "active_mode": bool(active_mode),
        "stimulus_waveform": stimulus_waveform if active_mode else None,
        "status": None,
        "returncode": None,
        "play_returncode": None,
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

    lock_fh = None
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
                align_to_fft_bin=(stimulus_waveform == "sine"),
            )

        if stop_requested():
            base["status"] = STANDBY_ALSA_BUSY
            base["detail"] = "yielded on stop signal"
            return base

        lock_fh = acquire_alsa_lock_nb(alsa_lock)
        if lock_fh is None:
            base["status"] = STANDBY_ALSA_BUSY
            base["detail"] = "lock held: %s" % alsa_lock
            return base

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
        play_cmd = None
        if active_mode:
            play_cmd = [tinyplay_bin, stim_wav, "-D", str(card)]
            if play_dev is not None:
                play_cmd.extend(["-d", str(play_dev)])

        run_res = run_capture_and_playback_window(
            cap_cmd=cap_cmd,
            cap_wav=cap_wav,
            window_s=window_s,
            play_cmd=play_cmd,
            require_playback=bool(active_mode),
        )
        rc = run_res["capture_returncode"]
        base["returncode"] = rc
        base["clean_sigint_exit"] = run_res["clean_sigint_exit"]
        base["play_returncode"] = run_res["play_returncode"]
        play_ok = run_res["play_ok"]
        play_spawned = run_res["play_spawned"]

        release_alsa_lock(lock_fh)
        lock_fh = None

        if stop_requested():
            base["status"] = STANDBY_ALSA_BUSY
            base["detail"] = "yielded on stop signal"
            return base

        if active_mode and not play_ok:
            base["status"] = STANDBY_UNSUPPORTED_RATE
            if play_spawned:
                base["detail"] = "tinyplay exited with code %s" % base["play_returncode"]
            else:
                base["detail"] = (
                    "tinyplay did not start because tinycap exited early (code %s)" % rc
                )
            return base

        if rc != 0:
            base["status"] = STANDBY_UNSUPPORTED_RATE
            base["detail"] = "tinycap exited with code %s" % rc
            return base

        pcm, wav_err = read_and_validate_wav_pcm16(
            cap_wav, expected_rate=rate, expected_channels=channels
        )
        if pcm is not None:
            captured_rate = int(pcm["sample_rate"])
            captured_channels = int(pcm["channels"])
            base["captured_sample_rate_hz"] = captured_rate
            base["captured_channels"] = captured_channels
            base["n_frames"] = pcm["n_frames"]
            base["non_zero_frames"] = pcm["non_zero_frames"]
            base["channel_rms"] = [round(r, 6) for r in pcm["channel_rms"]]
        if wav_err is not None:
            base["status"] = STANDBY_UNSUPPORTED_RATE
            base["detail"] = wav_err
            return base

        if active_mode and stimulus_waveform == "fmcw":
            spec = analyze_fmcw(
                pcm["channel_samples"][0],
                sample_rate=pcm["sample_rate"],
                freq_start_hz=carrier_hz,
                freq_end_hz=chirp_end_hz,
                sweep_s=DEFAULT_SWEEP_S,
            )
        else:
            spec = analyze_spectrum(
                pcm["channel_samples"][0],
                sample_rate=pcm["sample_rate"],
                carrier_hz=carrier_hz,
                isolate_steady_state=bool(active_mode),
            )
        base["spectrum"] = spec
        if spec is None:
            base["status"] = STANDBY_UNSUPPORTED_RATE
            if active_mode and stimulus_waveform == "fmcw":
                base["detail"] = (
                    "unable to compute FMCW spectrum for %.1f-%.1f Hz at %d Hz (%d frames)"
                    % (
                        float(carrier_hz),
                        float(chirp_end_hz),
                        captured_rate,
                        pcm["n_frames"],
                    )
                )
            else:
                base["detail"] = (
                    "unable to compute spectrum for %.1f Hz at %d Hz (%d frames)"
                    % (float(carrier_hz), captured_rate, pcm["n_frames"])
                )
            return base
        base["status"] = "OK"
        return base
    finally:
        _stop_child(play_proc, prefer_sigint=False)
        _stop_child(cap_proc, prefer_sigint=True, sigint_timeout=2.0)
        release_alsa_lock(lock_fh)
        lock_fh = None
        for path in (cap_wav, (cap_wav + ".ready") if cap_wav else None, stim_wav):
            if path and os.path.exists(path):
                try:
                    os.unlink(path)
                except OSError:
                    pass


def _probe_capture_format_matches(probe):
    """Return True if recorded WAV rate/channels match requested values (or were omitted)."""
    if not isinstance(probe, dict):
        return False
    rate_val = probe.get("rate_hz")
    captured_rate = probe.get("captured_sample_rate_hz")
    if captured_rate is not None:
        parsed_rate = as_positive_int(rate_val)
        parsed_captured_rate = as_positive_int(captured_rate)
        if (
            parsed_rate is None
            or parsed_captured_rate is None
            or parsed_captured_rate != parsed_rate
        ):
            return False
    elif rate_val is not None and as_positive_int(rate_val) is None:
        return False
    channels_val = probe.get("channels")
    captured_channels = probe.get("captured_channels")
    if captured_channels is not None:
        parsed_channels = as_positive_int(channels_val)
        parsed_captured_channels = as_positive_int(captured_channels)
        if (
            parsed_channels is None
            or parsed_captured_channels is None
            or parsed_captured_channels != parsed_channels
        ):
            return False
    elif channels_val is not None and as_positive_int(channels_val) is None:
        return False
    return True


def evaluate_graduation_gates(probes, active_probe=None, min_snr_db=10.0):
    """Evaluate graduation gates from real measured probe results."""
    all_runs = list(probes)
    if active_probe is not None:
        all_runs.append(active_probe)

    gate1_pass = any(
        isinstance(p, dict)
        and p.get("status") == "OK"
        and _probe_capture_format_matches(p)
        and as_positive_int(
            p["captured_sample_rate_hz"]
            if p.get("captured_sample_rate_hz") is not None
            else p.get("rate_hz")
        )
        in (48000, 96000)
        and is_strict_true(p.get("clean_sigint_exit"))
        and as_positive_int(p.get("non_zero_frames")) is not None
        for p in all_runs
    )

    min_snr_val = _finite_float(min_snr_db)
    gate2_pass = False
    for p in all_runs if min_snr_val is not None else ():
        if not isinstance(p, dict) or p.get("status") != "OK":
            continue
        if not _probe_capture_format_matches(p):
            continue
        if "non_zero_frames" in p and as_positive_int(p.get("non_zero_frames")) is None:
            continue
        spec = p.get("spectrum")
        if not isinstance(spec, dict) or not spec:
            continue
        analysis_mode = spec.get("analysis_mode")
        if analysis_mode == ANALYSIS_MODE_FMCW_DECHIRP:
            chirp_synced = spec.get("chirp_synced")
            if chirp_synced is not None and not is_strict_true(chirp_synced):
                continue
            sync_peak_ratio = spec.get("sync_peak_ratio")
            if sync_peak_ratio is not None:
                sync_ratio_val = _finite_float(sync_peak_ratio)
                if (
                    sync_ratio_val is None
                    or sync_ratio_val < FMCW_MIN_SYNC_PEAK_RATIO
                ):
                    continue
            elif not is_strict_true(chirp_synced):
                continue
            sweeps_val = _finite_float(spec.get("sweeps_analyzed"))
            beat_snr_val = _finite_float(spec.get("beat_snr_db"))
            motion_contrast_val = _finite_float(spec.get("motion_contrast_db"))
            if (
                sweeps_val is not None
                and sweeps_val >= 2
                and beat_snr_val is not None
                and beat_snr_val >= min_snr_val
                and motion_contrast_val is not None
                and motion_contrast_val >= min_snr_val
            ):
                gate2_pass = True
                break
        else:
            doppler_resolved = spec.get("doppler_resolved")
            if doppler_resolved is not None and not is_strict_true(doppler_resolved):
                continue
            doppler_band = spec.get("doppler_band_hz")
            if (
                isinstance(doppler_band, (list, tuple))
                and len(doppler_band) >= 1
                and doppler_band[0] is not None
            ):
                doppler_min_val = _finite_float(doppler_band[0])
                if doppler_min_val is None or doppler_min_val <= 0.0:
                    continue
            else:
                doppler_min_val = 20.0
            bin_width_hz = spec.get("bin_width_hz")
            if bin_width_hz is not None:
                bin_width_val = _finite_float(bin_width_hz)
                if (
                    bin_width_val is None
                    or bin_width_val <= 0.0
                    or BLACKMAN_HARRIS_MAINLOBE_HALF_BINS * bin_width_val
                    >= doppler_min_val
                ):
                    continue
            snr_val = _finite_float(spec.get("snr_db"))
            dop = spec.get("doppler")
            dom_snr_val = (
                _finite_float(dop.get("dominant_snr_db"))
                if isinstance(dop, dict)
                else None
            )
            if (
                snr_val is not None
                and snr_val >= min_snr_val
                and dom_snr_val is not None
                and dom_snr_val >= min_snr_val
            ):
                gate2_pass = True
                break

    return {
        "gate_1_high_rate_capture": {
            "requirement": "On-device tinycap at 48 kHz or 96 kHz produces non-zero 16-bit PCM frames with clean SIGINT exit.",
            "status": "PASS" if gate1_pass else "FAIL",
        },
        "gate_2_signal_and_doppler": {
            "requirement": (
                "CW: >= 10 dB carrier SNR and >= 10 dB Doppler shift (+/- 20 to 200 Hz); "
                "FMCW: chirp-synchronized (sync peak ratio >= %.1f), >= 10 dB dechirped beat SNR, "
                "and >= 10 dB multi-sweep motion contrast."
                % FMCW_MIN_SYNC_PEAK_RATIO
            ),
            "status": "PASS" if gate2_pass else "FAIL",
        },
        "gate_3_ptt_soak": {
            "requirement": "Soak run with zero missed PTT triggers in talk_ptt.py and zero orphaned tinycap or tinyplay processes.",
            "status": "UNVERIFIED_ON_DEVICE",
        },
        "ready_for_production_graduation": False,
    }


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
                        "captured_sample_rate_hz": None,
                        "channels": int(ch),
                        "captured_channels": None,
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
        passing_rates = [
            int(p["rate_hz"])
            for p in probes
            if p.get("status") == "OK"
            and p.get("spectrum") is not None
            and _probe_capture_format_matches(p)
        ]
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
        "alsa_device": {
            "card": card,
            "capture_dev": capture_dev,
            "play_dev": play_dev,
            "lock": alsa_lock,
        },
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
    parser.add_argument(
        "--card",
        type=int,
        default=ALSA_CARD,
        help=f"ALSA card number (default: {ALSA_CARD})",
    )
    parser.add_argument(
        "--capture-dev",
        type=int,
        default=ALSA_CAPTURE_DEV,
        help=f"ALSA capture PCM device number (default: {ALSA_CAPTURE_DEV})",
    )
    parser.add_argument(
        "--play-dev",
        type=int,
        default=None,
        help="Optional ALSA playback PCM device number for tinyplay -d",
    )
    parser.add_argument("--lock", default=ALSA_LOCK, help="Shared ALSA lock file path")
    parser.add_argument(
        "--output",
        default=OUT_PATH,
        help=f"Output JSON path (default: {OUT_PATH})",
    )
    return parser.parse_args(argv)


def main(argv=None):
    install_signal_handlers()
    reset_stop_flag()
    args = parse_args(argv)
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
        card=args.card,
        capture_dev=args.capture_dev,
        play_dev=args.play_dev,
    )
    sys.stdout.write(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
