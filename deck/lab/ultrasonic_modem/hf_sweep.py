#!/usr/bin/python3
"""Stage 1: On-device 16-22 kHz stepped-tone HF sweep and ALSA duplex characterization.

Probes speaker-to-mic transfer response from 16 kHz to 22 kHz in 500 Hz increments at
48 kHz and 96 kHz sample rates, measuring per-frequency SNR, noise floor, and harmonic
distortion using the radix-2 FFT and WAV helpers in ``deck/lab/acoustic_probe.py``.
Explicitly tests sequential half-duplex versus concurrent ``tinyplay`` and ``tinycap``
execution under ``LabInstanceLock`` and non-blocking ``/root/deck/alsa_pcm0c8.lock``.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

try:
    from deck.lab import acoustic_probe
    from deck.lab.gates import (
        as_finite_number,
        as_positive_int,
        as_strict_int,
        is_strict_true,
    )
    from deck.lab.runtime import (
        LabInstanceLock,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        lab_runtime_path,
    )
    from deck.lab.ultrasonic_modem import (
        ALSA_LOCK,
        DEFAULT_EVENTS_JSONL_PATH,
        DEFAULT_LOCK_FILE,
        DEFAULT_STORAGE_CAP_BYTES,
        DEFAULT_SWEEP_REPORT_PATH,
        DEFAULT_WINDOW_S,
        ENV_OPT_IN,
        MAX_WINDOW_S,
        MIN_WINDOW_S,
        MODULE_NAME,
        STANDBY,
        STANDBY_ALSA_BUSY,
        STANDBY_HALF_DUPLEX_NO_LOOPBACK,
        STANDBY_HF_UNUSABLE,
        STANDBY_NO_BINARY,
        STANDBY_OPT_IN_REQUIRED,
        STANDBY_UNSUPPORTED_RATE,
        TINYCAP,
        TINYPLAY,
        UNVERIFIED_HARDWARE_ASSUMPTIONS,
        is_opt_in_enabled,
        standby_report,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _pkg_dir = os.path.dirname(os.path.abspath(__file__))
    _lab_dir = os.path.dirname(_pkg_dir)
    _repo_root = os.path.dirname(os.path.dirname(_lab_dir))
    for _p in (_repo_root, _lab_dir):
        if _p not in sys.path:
            sys.path.append(_p)
    from deck.lab import acoustic_probe  # type: ignore
    from deck.lab.gates import (  # type: ignore
        as_finite_number,
        as_positive_int,
        as_strict_int,
        is_strict_true,
    )
    from deck.lab.runtime import (  # type: ignore
        LabInstanceLock,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        lab_runtime_path,
    )
    from deck.lab.ultrasonic_modem import (  # type: ignore
        ALSA_LOCK,
        DEFAULT_EVENTS_JSONL_PATH,
        DEFAULT_LOCK_FILE,
        DEFAULT_STORAGE_CAP_BYTES,
        DEFAULT_SWEEP_REPORT_PATH,
        DEFAULT_WINDOW_S,
        ENV_OPT_IN,
        MAX_WINDOW_S,
        MIN_WINDOW_S,
        MODULE_NAME,
        STANDBY,
        STANDBY_ALSA_BUSY,
        STANDBY_HALF_DUPLEX_NO_LOOPBACK,
        STANDBY_HF_UNUSABLE,
        STANDBY_NO_BINARY,
        STANDBY_OPT_IN_REQUIRED,
        STANDBY_UNSUPPORTED_RATE,
        TINYCAP,
        TINYPLAY,
        UNVERIFIED_HARDWARE_ASSUMPTIONS,
        is_opt_in_enabled,
        standby_report,
    )

SWEEP_START_HZ = 16000.0
SWEEP_END_HZ = 22000.0
SWEEP_STEP_HZ = 500.0
DEFAULT_SWEEP_FREQS_HZ: Tuple[float, ...] = tuple(
    float(f) for f in range(int(SWEEP_START_HZ), int(SWEEP_END_HZ) + 1, int(SWEEP_STEP_HZ))
)
DEFAULT_SWEEP_RATES: Tuple[int, ...] = (48000, 96000)

MODEM_PASSBAND_MIN_HZ = 18500.0
MODEM_PASSBAND_MAX_HZ = 21500.0
MIN_USABLE_SNR_DB = 10.0
MIN_CARRIER_SPACING_HZ = 500.0
MIN_NOISE_BINS = acoustic_probe.MIN_NOISE_BINS
DEFAULT_TONE_AMPLITUDE = 0.4


def _fold_frequency(freq_hz: float, sample_rate: float) -> Tuple[float, bool]:
    """Return (observed_freq_hz, is_aliased) folded into [0, sample_rate/2]."""
    nyquist = sample_rate / 2.0
    if freq_hz <= nyquist:
        return freq_hz, False
    rem = freq_hz % sample_rate
    if rem > nyquist:
        return sample_rate - rem, True
    return rem, True


def _peak_bin_power(
    freqs: Sequence[float],
    psd: Sequence[float],
    target_hz: float,
    half_bw_hz: float,
) -> Tuple[float, float]:
    """Return (peak_hz, peak_power) within target_hz +/- half_bw_hz."""
    candidates = [i for i, f in enumerate(freqs) if abs(f - target_hz) <= half_bw_hz]
    if not candidates:
        nearest = min(range(len(freqs)), key=lambda i: abs(freqs[i] - target_hz))
        candidates = [nearest]
    best = max(candidates, key=lambda i: psd[i])
    return freqs[best], psd[best]


def analyze_tone_response(
    samples: Sequence[float],
    sample_rate: int,
    tone_hz: float,
    *,
    noise_inner_hz: float = 200.0,
    noise_outer_hz: float = 1000.0,
) -> Optional[Dict[str, Any]]:
    """Measure tone SNR, noise floor, and 2nd/3rd harmonic distortion using radix-2 FFT.

    Reuses ``acoustic_probe.compute_psd`` and ``acoustic_probe.compute_adjacent_noise_floor``.
    Returns None if sample_rate Nyquist or sample length is insufficient.
    """
    nyquist = sample_rate / 2.0
    if tone_hz <= 0.0 or tone_hz >= nyquist - 25.0:
        return None

    freqs, psd, n_fft, n_avg = acoustic_probe.compute_psd(list(samples), sample_rate)
    if not freqs:
        return None

    df = float(sample_rate) / float(n_fft)
    eps = 1e-20
    noise_est = acoustic_probe.compute_adjacent_noise_floor(
        freqs,
        psd,
        tone_hz,
        sample_rate,
        n_fft,
        noise_inner_hz,
        noise_outer_hz,
        min_noise_bins=MIN_NOISE_BINS,
        eps=eps,
    )
    if noise_est is None:
        return None
    noise_floor_power, noise_bins = noise_est

    half_bw = max(20.0, df * 2.0)
    peak_hz, fund_power = _peak_bin_power(freqs, psd, tone_hz, half_bw)

    noise_floor_db = 10.0 * math.log10(noise_floor_power)
    snr_db = 10.0 * math.log10(max(fund_power, eps) / noise_floor_power)

    harmonics: List[Dict[str, Any]] = []
    harmonic_power_sum = 0.0
    for order in (2, 3):
        raw_h_hz = tone_hz * order
        obs_hz, aliased = _fold_frequency(raw_h_hz, float(sample_rate))
        if abs(obs_hz - tone_hz) <= half_bw * 1.5 or obs_hz <= df:
            continue
        h_peak_hz, h_power = _peak_bin_power(freqs, psd, obs_hz, half_bw)
        excess_power = max(0.0, h_power - noise_floor_power)
        harmonic_power_sum += excess_power
        h_rel_db = 10.0 * math.log10(max(h_power, eps) / max(fund_power, eps))
        harmonics.append(
            {
                "order": order,
                "nominal_hz": round(raw_h_hz, 2),
                "observed_hz": round(h_peak_hz, 2),
                "aliased": aliased,
                "power": h_power,
                "relative_db": round(h_rel_db, 2),
            }
        )

    thd_ratio = math.sqrt(harmonic_power_sum / max(fund_power, eps))
    thd_db = 20.0 * math.log10(max(thd_ratio, 1e-10))

    return {
        "tone_hz": float(tone_hz),
        "sample_rate_hz": int(sample_rate),
        "fft_size": n_fft,
        "frames_averaged": n_avg,
        "bin_width_hz": round(df, 3),
        "peak_hz": round(peak_hz, 2),
        "fundamental_power": fund_power,
        "noise_bins": noise_bins,
        "noise_floor_power": noise_floor_power,
        "noise_floor_db": round(noise_floor_db, 2),
        "snr_db": round(snr_db, 2),
        "thd_ratio": round(thd_ratio, 6),
        "thd_db": round(thd_db, 2),
        "harmonics": harmonics,
    }


def _extract_bin_rate_hz(entry: Mapping[str, Any]) -> Optional[int]:
    """Return integer sample rate for a sweep bin, falling back to metrics.sample_rate_hz."""
    if not isinstance(entry, Mapping):
        return None
    rate = entry.get("rate_hz")
    if rate is None:
        metrics = entry.get("metrics")
        if isinstance(metrics, Mapping):
            rate = metrics.get("sample_rate_hz")
    if rate is None:
        return None
    return as_positive_int(rate)


def _select_carriers_for_rate_group(
    entries: Sequence[Dict[str, Any]],
    *,
    min_hz: float,
    max_hz: float,
    min_snr_db: float,
    min_spacing_hz: float,
) -> Tuple[Dict[str, Any], float]:
    """Select BFSK/4-FSK carriers strictly within a single sample-rate bin group."""
    candidates: List[Tuple[float, float]] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        if entry.get("status") != "OK":
            continue
        metrics = entry.get("metrics") or {}
        if not isinstance(metrics, Mapping):
            continue
        raw_rate = entry.get("rate_hz")
        parsed_entry_rate = as_positive_int(raw_rate) if raw_rate is not None else None
        if raw_rate is not None and parsed_entry_rate is None:
            continue
        metrics_rate = metrics.get("sample_rate_hz")
        parsed_metrics_rate = (
            as_positive_int(metrics_rate) if metrics_rate is not None else None
        )
        if metrics_rate is not None and parsed_metrics_rate is None:
            continue
        if parsed_entry_rate is not None and parsed_metrics_rate is not None:
            if parsed_metrics_rate != parsed_entry_rate:
                continue
        rate_hz = (
            parsed_entry_rate if parsed_entry_rate is not None else parsed_metrics_rate
        )
        captured_rate = entry.get("captured_sample_rate_hz")
        if captured_rate is not None:
            parsed_captured_rate = as_positive_int(captured_rate)
            if (
                rate_hz is None
                or parsed_captured_rate is None
                or parsed_captured_rate != rate_hz
            ):
                continue
        has_channels_key = "channels" in entry and entry["channels"] is not None
        requested_channels = entry.get("channels", 1)
        parsed_requested_channels = as_positive_int(requested_channels)
        if has_channels_key and parsed_requested_channels is None:
            continue
        captured_channels = entry.get("captured_channels")
        if captured_channels is not None:
            parsed_captured_channels = as_positive_int(captured_channels)
            if (
                parsed_requested_channels is None
                or parsed_captured_channels is None
                or parsed_captured_channels != parsed_requested_channels
            ):
                continue
        f_val = as_finite_number(entry.get("tone_hz"))
        snr_val = as_finite_number(metrics.get("snr_db"))
        if f_val is None or snr_val is None:
            continue
        if min_hz <= f_val <= max_hz and snr_val >= min_snr_db:
            candidates.append((f_val, snr_val))

    # Deduplicate by frequency within this sample rate only
    best_by_freq: Dict[float, float] = {}
    for f_val, snr in candidates:
        if f_val not in best_by_freq or snr > best_by_freq[f_val]:
            best_by_freq[f_val] = snr

    ranked = sorted(best_by_freq.items(), key=lambda kv: (-kv[1], kv[0]))

    def _pick_spaced(count: int, spacing: float) -> List[float]:
        chosen: List[float] = []
        for f_val, _snr in ranked:
            if all(abs(f_val - c) >= spacing for c in chosen):
                chosen.append(f_val)
                if len(chosen) == count:
                    break
        return sorted(chosen) if len(chosen) == count else []

    # BFSK prefers 1000 Hz spacing when available, falling back to min_spacing_hz
    bfsk_carriers = _pick_spaced(2, max(1000.0, min_spacing_hz))
    if not bfsk_carriers:
        bfsk_carriers = _pick_spaced(2, min_spacing_hz)

    mfsk4_carriers = _pick_spaced(4, min_spacing_hz)

    usable_bins = [
        {"tone_hz": f, "snr_db": round(s, 2)}
        for f, s in sorted(best_by_freq.items(), key=lambda kv: kv[0])
    ]
    usable = len(bfsk_carriers) >= 2
    min_bfsk_snr = min(best_by_freq[f] for f in bfsk_carriers) if usable else float("-inf")
    return (
        {
            "usable": usable,
            "usable_bins": usable_bins,
            "recommended_bfsk_hz": bfsk_carriers,
            "recommended_4fsk_hz": mfsk4_carriers,
        },
        min_bfsk_snr,
    )


def select_passband_carriers(
    bin_results: Sequence[Dict[str, Any]],
    *,
    min_hz: float = MODEM_PASSBAND_MIN_HZ,
    max_hz: float = MODEM_PASSBAND_MAX_HZ,
    min_snr_db: float = MIN_USABLE_SNR_DB,
    min_spacing_hz: float = MIN_CARRIER_SPACING_HZ,
) -> Dict[str, Any]:
    """Select highest-SNR usable carriers in [min_hz, max_hz] per sample rate.

    Partitions ``bin_results`` by ``rate_hz`` (falling back to ``metrics["sample_rate_hz"]``)
    so bins from different sample rates are never merged. Selects one winning rate among
    rates with at least two usable BFSK carriers (preferring a usable 4-FSK set, then
    higher minimum BFSK SNR, breaking ties toward the lower sample rate). Legacy inputs
    whose entries omit rate metadata are evaluated as a single unlabeled group with
    ``recommended_sample_rate_hz=None``.
    """
    grouped_bins: Dict[Optional[int], List[Dict[str, Any]]] = {}
    for entry in bin_results:
        if not isinstance(entry, Mapping):
            continue
        rate_key = _extract_bin_rate_hz(entry)
        grouped_bins.setdefault(rate_key, []).append(entry)

    per_rate: Dict[str, Dict[str, Any]] = {}
    usable_candidates: List[Tuple[Tuple[int, int, float, int], Optional[int], Dict[str, Any]]] = []

    labeled_rates = sorted(r for r in grouped_bins if r is not None)
    ordered_keys: List[Optional[int]] = list(labeled_rates)
    if None in grouped_bins:
        ordered_keys.append(None)

    for rate_key in ordered_keys:
        group_res, min_bfsk_snr = _select_carriers_for_rate_group(
            grouped_bins[rate_key],
            min_hz=min_hz,
            max_hz=max_hz,
            min_snr_db=min_snr_db,
            min_spacing_hz=min_spacing_hz,
        )
        if rate_key is not None:
            per_rate[str(rate_key)] = {
                "rate_hz": rate_key,
                "usable": group_res["usable"],
                "usable_bins": group_res["usable_bins"],
                "recommended_bfsk_hz": group_res["recommended_bfsk_hz"],
                "recommended_4fsk_hz": group_res["recommended_4fsk_hz"],
            }
        if group_res["usable"]:
            has_4fsk = len(group_res["recommended_4fsk_hz"]) == 4
            rank_key = (
                0 if rate_key is not None else 1,
                0 if has_4fsk else 1,
                -min_bfsk_snr,
                rate_key if rate_key is not None else 0,
            )
            usable_candidates.append((rank_key, rate_key, group_res))

    if usable_candidates:
        usable_candidates.sort(key=lambda item: item[0])
        _rank, winning_rate, winning_group = usable_candidates[0]
        return {
            "usable": True,
            "passband_hz": [min_hz, max_hz],
            "min_snr_db": min_snr_db,
            "recommended_sample_rate_hz": winning_rate,
            "usable_bins": winning_group["usable_bins"],
            "recommended_bfsk_hz": winning_group["recommended_bfsk_hz"],
            "recommended_4fsk_hz": winning_group["recommended_4fsk_hz"],
            "per_rate": per_rate,
        }

    return {
        "usable": False,
        "passband_hz": [min_hz, max_hz],
        "min_snr_db": min_snr_db,
        "recommended_sample_rate_hz": None,
        "usable_bins": [],
        "recommended_bfsk_hz": [],
        "recommended_4fsk_hz": [],
        "per_rate": per_rate,
    }


def _bound_window(window_s: float) -> float:
    val = as_finite_number(window_s)
    if val is None:
        raise ValueError(f"window_s must be a finite number, got {window_s!r}")
    return max(MIN_WINDOW_S, min(MAX_WINDOW_S, val))


def run_sequential_half_duplex_probe(
    *,
    rate: int,
    tone_hz: float = 19000.0,
    window_s: float = DEFAULT_WINDOW_S,
    tinycap_bin: str = TINYCAP,
    tinyplay_bin: str = TINYPLAY,
    alsa_lock: str = ALSA_LOCK,
    card: int = acoustic_probe.ALSA_CARD,
    capture_dev: int = acoustic_probe.ALSA_CAPTURE_DEV,
    play_dev: Optional[int] = None,
    amplitude: float = DEFAULT_TONE_AMPLITUDE,
) -> Dict[str, Any]:
    """Explicitly probe sequential half-duplex: tinyplay finishes before tinycap starts."""
    win = _bound_window(window_s)
    result: Dict[str, Any] = {
        "mode": "sequential_half_duplex",
        "rate_hz": int(rate),
        "captured_sample_rate_hz": None,
        "channels": 1,
        "captured_channels": None,
        "tone_hz": float(tone_hz),
        "window_s": win,
        "status": None,
        "play_returncode": None,
        "capture_returncode": None,
        "clean_sigint_exit": False,
        "n_frames": 0,
        "non_zero_frames": 0,
        "loopback_capable": False,
        "metrics": None,
    }

    if not acoustic_probe.is_executable(tinycap_bin):
        result["status"] = STANDBY_NO_BINARY
        result["detail"] = f"missing executable: {tinycap_bin}"
        return result
    if not acoustic_probe.is_executable(tinyplay_bin):
        result["status"] = STANDBY_NO_BINARY
        result["detail"] = f"missing executable: {tinyplay_bin}"
        return result
    if acoustic_probe.stop_requested():
        result["status"] = STANDBY_ALSA_BUSY
        result["detail"] = "yielded on stop signal"
        return result

    lock_fh = None
    play_proc = None
    cap_proc = None
    stim_wav = None
    cap_wav = None
    try:
        fd_stim, stim_wav = tempfile.mkstemp(prefix="lab_hf_seq_tx_", suffix=".wav")
        os.close(fd_stim)
        fd_cap, cap_wav = tempfile.mkstemp(prefix="lab_hf_seq_rx_", suffix=".wav")
        os.close(fd_cap)

        acoustic_probe.generate_stimulus_wav(
            stim_wav,
            sample_rate=rate,
            duration_s=min(0.5, win * 0.5),
            waveform="sine",
            freq_start_hz=tone_hz,
            amplitude=amplitude,
        )

        if acoustic_probe.stop_requested():
            result["status"] = STANDBY_ALSA_BUSY
            result["detail"] = "yielded on stop signal"
            return result

        lock_fh = acoustic_probe.acquire_alsa_lock_nb(alsa_lock)
        if lock_fh is None:
            result["status"] = STANDBY_ALSA_BUSY
            result["detail"] = f"lock held: {alsa_lock}"
            return result

        # Turn 1: transmit via tinyplay and wait for completion
        play_cmd = [tinyplay_bin, stim_wav, "-D", str(card)]
        if play_dev is not None:
            play_cmd.extend(["-d", str(play_dev)])
        play_proc = subprocess.Popen(
            play_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        play_deadline = time.monotonic() + win + 1.0
        while time.monotonic() < play_deadline:
            if acoustic_probe.stop_requested():
                break
            if play_proc.poll() is not None:
                break
            time.sleep(0.02)
        play_rc = acoustic_probe._stop_child(play_proc, prefer_sigint=False)
        play_proc = None
        result["play_returncode"] = play_rc

        if acoustic_probe.stop_requested():
            acoustic_probe.release_alsa_lock(lock_fh)
            lock_fh = None
            result["status"] = STANDBY_ALSA_BUSY
            result["detail"] = "yielded on stop signal during sequential playback"
            return result
        if play_rc != 0:
            acoustic_probe.release_alsa_lock(lock_fh)
            lock_fh = None
            result["status"] = STANDBY_UNSUPPORTED_RATE
            result["detail"] = f"tinyplay exited with code {play_rc}"
            return result

        # Turn 2: capture via tinycap in bounded window
        cap_cmd = [
            tinycap_bin,
            cap_wav,
            "-D",
            str(card),
            "-d",
            str(capture_dev),
            "-c",
            "1",
            "-b",
            str(acoustic_probe.DEFAULT_BITS),
            "-r",
            str(rate),
        ]
        cap_proc = subprocess.Popen(
            cap_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        acoustic_probe._wait_capture_ready(cap_proc, cap_wav)
        if not acoustic_probe.stop_requested() and cap_proc.poll() is None:
            cap_deadline = time.monotonic() + win
            while time.monotonic() < cap_deadline:
                if acoustic_probe.stop_requested():
                    break
                if cap_proc.poll() is not None:
                    break
                time.sleep(min(0.05, max(0.0, cap_deadline - time.monotonic())))

        cap_rc = acoustic_probe._stop_child(cap_proc, prefer_sigint=True, sigint_timeout=3.0)
        cap_proc = None
        result["capture_returncode"] = cap_rc
        result["clean_sigint_exit"] = cap_rc == 0

        acoustic_probe.release_alsa_lock(lock_fh)
        lock_fh = None

        if acoustic_probe.stop_requested():
            result["status"] = STANDBY_ALSA_BUSY
            result["detail"] = "yielded on stop signal during sequential capture"
            return result
        if cap_rc != 0:
            result["status"] = STANDBY_UNSUPPORTED_RATE
            result["detail"] = f"tinycap exited with code {cap_rc}"
            return result

        pcm, wav_err = acoustic_probe.read_and_validate_wav_pcm16(
            cap_wav, expected_rate=rate, expected_channels=1
        )
        if pcm is not None:
            result["captured_sample_rate_hz"] = int(pcm["sample_rate"])
            result["captured_channels"] = int(pcm["channels"])
            result["n_frames"] = pcm["n_frames"]
            result["non_zero_frames"] = pcm["non_zero_frames"]
        if wav_err is not None:
            result["status"] = STANDBY_UNSUPPORTED_RATE
            result["detail"] = wav_err
            return result

        result["metrics"] = None
        result["loopback_capable"] = False
        result["detail"] = (
            "Sequential half-duplex verified (tinyplay completed before tinycap started); "
            "TX-then-RX separation prevents acoustic loopback tone measurement."
        )
        result["status"] = "OK"
        return result
    finally:
        acoustic_probe._stop_child(play_proc, prefer_sigint=False)
        acoustic_probe._stop_child(cap_proc, prefer_sigint=True, sigint_timeout=2.0)
        acoustic_probe.release_alsa_lock(lock_fh)
        lock_fh = None
        for path in (stim_wav, cap_wav, (cap_wav + ".ready") if cap_wav else None):
            if path and os.path.exists(path):
                try:
                    os.unlink(path)
                except OSError:
                    pass


def run_concurrent_duplex_probe(
    *,
    rate: int,
    tone_hz: float,
    window_s: float = DEFAULT_WINDOW_S,
    tinycap_bin: str = TINYCAP,
    tinyplay_bin: str = TINYPLAY,
    alsa_lock: str = ALSA_LOCK,
    card: int = acoustic_probe.ALSA_CARD,
    capture_dev: int = acoustic_probe.ALSA_CAPTURE_DEV,
    play_dev: Optional[int] = None,
    amplitude: float = DEFAULT_TONE_AMPLITUDE,
) -> Dict[str, Any]:
    """Run concurrent tinyplay + tinycap for a single stepped tone under ALSA_LOCK."""
    win = _bound_window(window_s)
    result: Dict[str, Any] = {
        "mode": "concurrent_duplex",
        "rate_hz": int(rate),
        "captured_sample_rate_hz": None,
        "channels": 1,
        "captured_channels": None,
        "tone_hz": float(tone_hz),
        "window_s": win,
        "status": None,
        "play_returncode": None,
        "capture_returncode": None,
        "clean_sigint_exit": False,
        "n_frames": 0,
        "non_zero_frames": 0,
        "metrics": None,
    }

    if not acoustic_probe.is_executable(tinycap_bin):
        result["status"] = STANDBY_NO_BINARY
        result["detail"] = f"missing executable: {tinycap_bin}"
        return result
    if not acoustic_probe.is_executable(tinyplay_bin):
        result["status"] = STANDBY_NO_BINARY
        result["detail"] = f"missing executable: {tinyplay_bin}"
        return result
    if acoustic_probe.stop_requested():
        result["status"] = STANDBY_ALSA_BUSY
        result["detail"] = "yielded on stop signal"
        return result

    lock_fh = None
    play_proc = None
    cap_proc = None
    stim_wav = None
    cap_wav = None
    try:
        fd_stim, stim_wav = tempfile.mkstemp(prefix="lab_hf_tx_", suffix=".wav")
        os.close(fd_stim)
        fd_cap, cap_wav = tempfile.mkstemp(prefix="lab_hf_rx_", suffix=".wav")
        os.close(fd_cap)

        acoustic_probe.generate_stimulus_wav(
            stim_wav,
            sample_rate=rate,
            duration_s=win + 0.25,
            waveform="sine",
            freq_start_hz=tone_hz,
            amplitude=amplitude,
        )

        if acoustic_probe.stop_requested():
            result["status"] = STANDBY_ALSA_BUSY
            result["detail"] = "yielded on stop signal"
            return result

        lock_fh = acoustic_probe.acquire_alsa_lock_nb(alsa_lock)
        if lock_fh is None:
            result["status"] = STANDBY_ALSA_BUSY
            result["detail"] = f"lock held: {alsa_lock}"
            return result

        cap_cmd = [
            tinycap_bin,
            cap_wav,
            "-D",
            str(card),
            "-d",
            str(capture_dev),
            "-c",
            "1",
            "-b",
            str(acoustic_probe.DEFAULT_BITS),
            "-r",
            str(rate),
        ]
        play_cmd = [tinyplay_bin, stim_wav, "-D", str(card)]
        if play_dev is not None:
            play_cmd.extend(["-d", str(play_dev)])

        run_res = acoustic_probe.run_capture_and_playback_window(
            cap_cmd=cap_cmd,
            cap_wav=cap_wav,
            window_s=win,
            play_cmd=play_cmd,
            require_playback=True,
        )
        cap_rc = run_res["capture_returncode"]
        result["capture_returncode"] = cap_rc
        result["clean_sigint_exit"] = run_res["clean_sigint_exit"]
        result["play_returncode"] = run_res["play_returncode"]
        play_ok = run_res["play_ok"]
        play_spawned = run_res["play_spawned"]

        acoustic_probe.release_alsa_lock(lock_fh)
        lock_fh = None

        if acoustic_probe.stop_requested():
            result["status"] = STANDBY_ALSA_BUSY
            result["detail"] = "yielded on stop signal"
            return result
        if not play_ok:
            result["status"] = STANDBY_UNSUPPORTED_RATE
            if play_spawned:
                result["detail"] = f"tinyplay exited with code {result['play_returncode']}"
            else:
                result["detail"] = (
                    f"tinyplay did not start because tinycap exited early (code {cap_rc})"
                )
            return result
        if cap_rc != 0:
            result["status"] = STANDBY_UNSUPPORTED_RATE
            result["detail"] = f"tinycap exited with code {cap_rc}"
            return result

        pcm, wav_err = acoustic_probe.read_and_validate_wav_pcm16(
            cap_wav, expected_rate=rate, expected_channels=1
        )
        if pcm is not None:
            captured_rate = int(pcm["sample_rate"])
            result["captured_sample_rate_hz"] = captured_rate
            result["captured_channels"] = int(pcm["channels"])
            result["n_frames"] = pcm["n_frames"]
            result["non_zero_frames"] = pcm["non_zero_frames"]
        if wav_err is not None:
            result["status"] = STANDBY_UNSUPPORTED_RATE
            result["detail"] = wav_err
            return result

        result["metrics"] = analyze_tone_response(
            pcm["channel_samples"][0], pcm["sample_rate"], tone_hz
        )
        if result["metrics"] is None:
            result["status"] = STANDBY_UNSUPPORTED_RATE
            result["detail"] = (
                f"unable to compute tone metrics for {float(tone_hz):.1f} Hz at "
                f"{captured_rate} Hz ({pcm['n_frames']} frames)"
            )
            return result
        result["status"] = "OK"
        return result
    finally:
        acoustic_probe._stop_child(play_proc, prefer_sigint=False)
        acoustic_probe._stop_child(cap_proc, prefer_sigint=True, sigint_timeout=2.0)
        acoustic_probe.release_alsa_lock(lock_fh)
        lock_fh = None
        for path in (stim_wav, cap_wav, (cap_wav + ".ready") if cap_wav else None):
            if path and os.path.exists(path):
                try:
                    os.unlink(path)
                except OSError:
                    pass


def _probe_format_matches(
    probe: Mapping[str, Any],
    *,
    fallback_rate: Any = None,
    require_explicit: bool = False,
) -> bool:
    """Return True if captured WAV rate and channels match requested values."""
    if not isinstance(probe, Mapping):
        return False
    rate_val = probe.get("rate_hz", fallback_rate)
    captured_rate = probe.get("captured_sample_rate_hz")
    if require_explicit and (rate_val is None or captured_rate is None):
        return False
    parsed_rate = as_positive_int(rate_val) if rate_val is not None else None
    if rate_val is not None and parsed_rate is None:
        return False
    if captured_rate is not None:
        parsed_captured_rate = as_positive_int(captured_rate)
        if (
            parsed_rate is None
            or parsed_captured_rate is None
            or parsed_captured_rate != parsed_rate
        ):
            return False

    has_channels_key = "channels" in probe and probe["channels"] is not None
    expected_channels = probe.get("channels", 1)
    parsed_expected_channels = as_positive_int(expected_channels)
    if has_channels_key and parsed_expected_channels is None:
        return False
    captured_channels = probe.get("captured_channels")
    if require_explicit and captured_channels is None:
        return False
    if captured_channels is not None:
        parsed_captured_channels = as_positive_int(captured_channels)
        if (
            parsed_expected_channels is None
            or parsed_captured_channels is None
            or parsed_captured_channels != parsed_expected_channels
        ):
            return False
    return True


def _has_valid_concurrent_metrics(probe: Mapping[str, Any]) -> bool:
    """Return True if concurrent duplex metrics are present with finite SNR and matching rate."""
    metrics = probe.get("metrics")
    if not isinstance(metrics, Mapping):
        return False
    if as_finite_number(metrics.get("snr_db")) is None:
        return False
    rate_val = probe.get("rate_hz")
    metrics_rate = metrics.get("sample_rate_hz")
    if rate_val is not None and metrics_rate is not None:
        parsed_rate = as_positive_int(rate_val)
        parsed_metrics_rate = as_positive_int(metrics_rate)
        if (
            parsed_rate is None
            or parsed_metrics_rate is None
            or parsed_metrics_rate != parsed_rate
        ):
            return False
    return True


def _is_verified_concurrent_ok(probe: Any) -> bool:
    """Return True only when a concurrent duplex probe passed with verified playback and PCM."""
    if not isinstance(probe, Mapping):
        return False
    if probe.get("status") != "OK":
        return False
    play_rc = as_strict_int(probe.get("play_returncode"))
    if play_rc not in (0, -signal.SIGTERM):
        return False
    if not _probe_format_matches(probe, require_explicit=True):
        return False
    if not _has_valid_concurrent_metrics(probe):
        return False
    return True


def _evaluate_hardware_assumptions(
    bin_results: Sequence[Dict[str, Any]],
    duplex_matrix: Dict[str, Any],
    passband: Dict[str, Any],
) -> Dict[str, str]:
    assumptions = dict(UNVERIFIED_HARDWARE_ASSUMPTIONS)
    ok_rate_set = set()

    def _collect_ok_probe_rate(probe: Any, fallback_rate: Any = None) -> None:
        if isinstance(probe, Mapping) and probe.get("status") == "OK":
            parsed_rate = as_positive_int(probe.get("rate_hz", fallback_rate))
            if parsed_rate is None:
                return
            if not _probe_format_matches(probe, fallback_rate=fallback_rate):
                return
            ok_rate_set.add(parsed_rate)

    for r in bin_results:
        _collect_ok_probe_rate(r)

    _collect_ok_probe_rate(duplex_matrix.get("sequential_half_duplex"))
    _collect_ok_probe_rate(duplex_matrix.get("concurrent_duplex"))
    per_rate = duplex_matrix.get("per_rate")
    per_rate_entries = (
        per_rate.values()
        if isinstance(per_rate, Mapping)
        else (per_rate if isinstance(per_rate, (list, tuple)) else ())
    )
    for entry in per_rate_entries:
        if not isinstance(entry, Mapping):
            continue
        entry_rate = entry.get("rate_hz")
        _collect_ok_probe_rate(entry.get("sequential_half_duplex"), entry_rate)
        _collect_ok_probe_rate(entry.get("concurrent_duplex"), entry_rate)

    ok_rates = sorted(ok_rate_set)
    if ok_rates:
        assumptions["codec_48khz_96khz_support"] = (
            "VERIFIED_48K_96K"
            if (48000 in ok_rates and 96000 in ok_rates)
            else f"VERIFIED_PARTIAL_{'_'.join(str(r) for r in ok_rates)}"
        )

    above_18k = []
    for r in bin_results:
        if not isinstance(r, Mapping) or r.get("status") != "OK":
            continue
        if not _probe_format_matches(r):
            continue
        tone_hz = as_finite_number(r.get("tone_hz"))
        if tone_hz is not None and tone_hz > 18000.0:
            above_18k.append(r)
    if above_18k:
        if isinstance(passband, Mapping) and is_strict_true(passband.get("usable")):
            assumptions["microphone_rolloff_above_18khz"] = "VERIFIED_USABLE_PASSBAND"
            assumptions["speaker_rolloff_above_18khz"] = "VERIFIED_USABLE_PASSBAND"
        else:
            assumptions["microphone_rolloff_above_18khz"] = "MEASURED_INSUFFICIENT_SNR"
            assumptions["speaker_rolloff_above_18khz"] = "MEASURED_INSUFFICIENT_SNR"

    seq = duplex_matrix.get("sequential_half_duplex")
    conc = duplex_matrix.get("concurrent_duplex")
    if _is_verified_concurrent_ok(conc):
        assumptions["concurrent_tinyplay_capture_duplex"] = "VERIFIED_CONCURRENT_OK"
    elif (
        isinstance(seq, Mapping)
        and seq.get("status") == "OK"
        and _probe_format_matches(seq)
        and isinstance(conc, Mapping)
        and conc.get("status") == STANDBY_UNSUPPORTED_RATE
    ):
        assumptions["concurrent_tinyplay_capture_duplex"] = "FAILED_USE_HALF_DUPLEX"

    return assumptions


def evaluate_stage1_graduation_gates(
    passband: Dict[str, Any],
    duplex_matrix: Dict[str, Any],
) -> Dict[str, Any]:
    """Evaluate Stage 1 readiness while keeping production graduation false until Stage 2 & soak."""
    seq = duplex_matrix.get("sequential_half_duplex")
    conc = duplex_matrix.get("concurrent_duplex")

    seq_ok = (
        isinstance(seq, Mapping)
        and seq.get("status") == "OK"
        and _probe_format_matches(seq, require_explicit=True)
        and is_strict_true(seq.get("clean_sigint_exit"))
        and as_positive_int(seq.get("non_zero_frames")) is not None
    )
    conc_measured = isinstance(conc, Mapping) and (
        conc.get("status") == STANDBY_UNSUPPORTED_RATE
        or (
            _is_verified_concurrent_ok(conc)
            and is_strict_true(conc.get("clean_sigint_exit"))
            and as_positive_int(conc.get("non_zero_frames")) is not None
        )
    )
    passband_usable = isinstance(passband, Mapping) and is_strict_true(
        passband.get("usable")
    )

    return {
        "stage_1_passband_above_18khz": {
            "requirement": "At least two 500 Hz-spaced carriers in 18.5-21.5 kHz exceed 10 dB SNR on TB-X704V.",
            "status": "PASS" if passband_usable else "FAIL",
        },
        "stage_1_duplex_characterization": {
            "requirement": "Sequential half-duplex and concurrent tinyplay/tinycap behavior measured on TB-X704V.",
            "status": "PASS" if (seq_ok and conc_measured) else "FAIL",
        },
        "stage_2_airgap_100_packet_ber_per": {
            "requirement": "100-packet real air-gap test (0.3-1.0 m) with BER < 1e-3 and PER < 5%.",
            "status": "UNVERIFIED_ON_DEVICE",
        },
        "stage_3_ptt_30min_soak": {
            "requirement": "30-minute soak test with zero missed talk_ptt.py triggers and zero orphaned processes.",
            "status": "UNVERIFIED_ON_DEVICE",
        },
        "ready_for_production_graduation": False,
    }


def run_hf_sweep(
    *,
    rates: Sequence[int] = DEFAULT_SWEEP_RATES,
    freqs_hz: Sequence[float] = DEFAULT_SWEEP_FREQS_HZ,
    window_s: float = DEFAULT_WINDOW_S,
    tinycap_bin: str = TINYCAP,
    tinyplay_bin: str = TINYPLAY,
    alsa_lock: str = ALSA_LOCK,
    lock_file: Optional[str] = None,
    report_path: Optional[str] = None,
    jsonl_path: Optional[str] = None,
    max_jsonl_bytes: int = DEFAULT_STORAGE_CAP_BYTES,
    card: int = acoustic_probe.ALSA_CARD,
    capture_dev: int = acoustic_probe.ALSA_CAPTURE_DEV,
    play_dev: Optional[int] = None,
    amplitude: float = DEFAULT_TONE_AMPLITUDE,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Run Stage 1 stepped-tone HF sweep (16-22 kHz @ 500 Hz, 48/96 kHz) + duplex probe."""
    resolved_lock = lock_file or str(lab_runtime_path(MODULE_NAME, "ultrasonic_modem.lock", env=env))
    resolved_report = report_path or str(
        lab_runtime_path(MODULE_NAME, "hf_sweep_report.json", env=env)
    )
    resolved_jsonl = jsonl_path or str(
        lab_runtime_path(MODULE_NAME, "ultrasonic_modem.jsonl", env=env)
    )

    def _emit_standby(status: str, reason: str, detail: str, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        payload = standby_report(
            stage="stage1_hf_sweep",
            status=status,
            reason=reason,
            detail=detail,
            extra=extra,
        )
        return payload

    if not is_opt_in_enabled(env=env):
        return _emit_standby(
            STANDBY,
            STANDBY_OPT_IN_REQUIRED,
            f"Set {ENV_OPT_IN}=1 to enable ultrasonic HF sweep.",
        )

    if not acoustic_probe.is_executable(tinycap_bin):
        return _emit_standby(
            STANDBY_NO_BINARY,
            STANDBY_NO_BINARY,
            f"missing executable: {tinycap_bin}",
        )
    if not acoustic_probe.is_executable(tinyplay_bin):
        return _emit_standby(
            STANDBY_NO_BINARY,
            STANDBY_NO_BINARY,
            f"missing executable: {tinyplay_bin}",
        )

    instance_lock = LabInstanceLock(resolved_lock)
    lock_res = instance_lock.try_acquire()
    if not lock_res.acquired:
        return _emit_standby(
            STANDBY_LOCK_CONTENDED,
            lock_res.reason,
            f"instance lock busy: {resolved_lock}",
            extra={"lock": lock_res.to_dict()},
        )

    try:
        # Check ALSA lock up-front so we yield immediately with zero spawned processes
        alsa_probe_fh = acoustic_probe.acquire_alsa_lock_nb(alsa_lock)
        if alsa_probe_fh is None:
            return _emit_standby(
                STANDBY_ALSA_BUSY,
                STANDBY_ALSA_BUSY,
                f"ALSA lock held (e.g. talk_ptt.py active): {alsa_lock}",
            )
        acoustic_probe.release_alsa_lock(alsa_probe_fh)

        win = _bound_window(window_s)
        candidate_rates = list(dict.fromkeys(int(r) for r in rates)) if rates else [48000]
        probe_tone = 19000.0

        per_rate_probes: Dict[str, Dict[str, Any]] = {}
        seq_ok_rates: List[int] = []
        concurrent_ok_rates: List[int] = []

        for probe_rate in candidate_rates:
            if acoustic_probe.stop_requested():
                return _emit_standby(
                    STANDBY_ALSA_BUSY,
                    STANDBY_ALSA_BUSY,
                    "Yielded immediately on stop signal during duplex probe.",
                )

            seq_res = run_sequential_half_duplex_probe(
                rate=probe_rate,
                tone_hz=probe_tone,
                window_s=win,
                tinycap_bin=tinycap_bin,
                tinyplay_bin=tinyplay_bin,
                alsa_lock=alsa_lock,
                card=card,
                capture_dev=capture_dev,
                play_dev=play_dev,
                amplitude=amplitude,
            )
            if seq_res["status"] == STANDBY_ALSA_BUSY:
                return _emit_standby(
                    STANDBY_ALSA_BUSY,
                    STANDBY_ALSA_BUSY,
                    seq_res.get("detail", "ALSA lock contended during sequential probe"),
                )

            conc_res: Optional[Dict[str, Any]] = None
            if seq_res["status"] == "OK":
                seq_ok_rates.append(probe_rate)
                if acoustic_probe.stop_requested():
                    return _emit_standby(
                        STANDBY_ALSA_BUSY,
                        STANDBY_ALSA_BUSY,
                        "Yielded immediately on stop signal during duplex probe.",
                    )
                conc_res = run_concurrent_duplex_probe(
                    rate=probe_rate,
                    tone_hz=probe_tone,
                    window_s=win,
                    tinycap_bin=tinycap_bin,
                    tinyplay_bin=tinyplay_bin,
                    alsa_lock=alsa_lock,
                    card=card,
                    capture_dev=capture_dev,
                    play_dev=play_dev,
                    amplitude=amplitude,
                )
                if conc_res["status"] == STANDBY_ALSA_BUSY:
                    return _emit_standby(
                        STANDBY_ALSA_BUSY,
                        STANDBY_ALSA_BUSY,
                        conc_res.get("detail", "ALSA lock contended during concurrent probe"),
                    )
                if conc_res["status"] == "OK":
                    concurrent_ok_rates.append(probe_rate)

            per_rate_probes[str(probe_rate)] = {
                "rate_hz": probe_rate,
                "sequential_half_duplex": seq_res,
                "concurrent_duplex": conc_res,
            }

        if concurrent_ok_rates:
            best_rate = concurrent_ok_rates[0]
            recommended_mode = "half_duplex_default_duplex_capable"
        elif seq_ok_rates:
            best_rate = seq_ok_rates[0]
            recommended_mode = "half_duplex"
        else:
            best_rate = candidate_rates[0]
            recommended_mode = "unsupported_rate"

        best_entry = per_rate_probes[str(best_rate)]
        duplex_matrix = {
            "sequential_half_duplex": best_entry["sequential_half_duplex"],
            "concurrent_duplex": best_entry["concurrent_duplex"],
            "per_rate": per_rate_probes,
            "recommended_mode": recommended_mode,
        }

        bin_results: List[Dict[str, Any]] = []
        if recommended_mode == "half_duplex":
            passband = select_passband_carriers(bin_results)
            overall_status = STANDBY_HALF_DUPLEX_NO_LOOPBACK
            standby_flag = True
            reason = STANDBY_HALF_DUPLEX_NO_LOOPBACK
        elif recommended_mode == "unsupported_rate":
            passband = select_passband_carriers(bin_results)
            overall_status = STANDBY_UNSUPPORTED_RATE
            standby_flag = True
            reason = STANDBY_UNSUPPORTED_RATE
        else:
            aborted_busy = False
            for rate in concurrent_ok_rates:
                for tone_hz in freqs_hz:
                    if acoustic_probe.stop_requested():
                        aborted_busy = True
                        break
                    step_res = run_concurrent_duplex_probe(
                        rate=int(rate),
                        tone_hz=float(tone_hz),
                        window_s=win,
                        tinycap_bin=tinycap_bin,
                        tinyplay_bin=tinyplay_bin,
                        alsa_lock=alsa_lock,
                        card=card,
                        capture_dev=capture_dev,
                        play_dev=play_dev,
                        amplitude=amplitude,
                    )
                    bin_results.append(step_res)
                    if step_res["status"] == STANDBY_ALSA_BUSY:
                        aborted_busy = True
                        break
                if aborted_busy:
                    break

            if aborted_busy:
                return _emit_standby(
                    STANDBY_ALSA_BUSY,
                    STANDBY_ALSA_BUSY,
                    "Yielded immediately on ALSA lock contention or stop signal during sweep.",
                    extra={"partial_bins": len(bin_results)},
                )

            passband = select_passband_carriers(bin_results)
            any_ok = any(r.get("status") == "OK" for r in bin_results)
            if not any_ok:
                overall_status = STANDBY_UNSUPPORTED_RATE
                standby_flag = True
                reason = STANDBY_UNSUPPORTED_RATE
            elif not passband["usable"]:
                overall_status = STANDBY_HF_UNUSABLE
                standby_flag = True
                reason = STANDBY_HF_UNUSABLE
            else:
                overall_status = "OK"
                standby_flag = False
                reason = "PASSBAND_VERIFIED"

        payload: Dict[str, Any] = {
            "ts": time.strftime("%FT%T%z"),
            "module": MODULE_NAME,
            "stage": "stage1_hf_sweep",
            "status": overall_status,
            "standby": standby_flag,
            "reason": reason,
            "rates_hz": candidate_rates,
            "freqs_hz": [float(f) for f in freqs_hz],
            "window_s": win,
            "alsa_device": {
                "card": card,
                "capture_dev": capture_dev,
                "play_dev": play_dev,
                "lock": alsa_lock,
            },
            "duplex_probe": duplex_matrix,
            "sweep_bins": bin_results,
            "passband": passband,
            "unverified_hardware_assumptions": _evaluate_hardware_assumptions(
                bin_results, duplex_matrix, passband
            ),
            "graduation_gates": evaluate_stage1_graduation_gates(passband, duplex_matrix),
        }

        if resolved_report:
            acoustic_probe.atomic_write_json(resolved_report, payload)
        if resolved_jsonl:
            writer = RotatingJsonlWriter(
                resolved_jsonl, max_total_bytes=max_jsonl_bytes
            )
            writer.append(
                {
                    "ts": payload["ts"],
                    "event": "stage1_hf_sweep",
                    "status": payload["status"],
                    "reason": payload["reason"],
                    "passband": passband,
                    "duplex_recommended_mode": duplex_matrix["recommended_mode"],
                }
            )
        return payload
    finally:
        instance_lock.release()


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Stage 1 ultrasonic HF characterization sweep (16-22 kHz @ 500 Hz, 48/96 kHz). "
            f"Requires {ENV_OPT_IN}=1."
        )
    )
    parser.add_argument(
        "--rates",
        default="48000,96000",
        help="Comma-separated sample rates in Hz (default: 48000,96000)",
    )
    parser.add_argument(
        "--start-hz",
        type=float,
        default=SWEEP_START_HZ,
        help="Sweep start frequency in Hz (default: 16000)",
    )
    parser.add_argument(
        "--end-hz",
        type=float,
        default=SWEEP_END_HZ,
        help="Sweep end frequency in Hz (default: 22000)",
    )
    parser.add_argument(
        "--step-hz",
        type=float,
        default=SWEEP_STEP_HZ,
        help="Sweep step size in Hz (default: 500)",
    )
    parser.add_argument(
        "--window",
        type=float,
        default=DEFAULT_WINDOW_S,
        help="Bounded capture window in seconds (1.0-2.0, default: 1.5)",
    )
    parser.add_argument("--tinycap", default=TINYCAP, help="Path to tinycap binary")
    parser.add_argument("--tinyplay", default=TINYPLAY, help="Path to tinyplay binary")
    parser.add_argument(
        "--card",
        type=int,
        default=acoustic_probe.ALSA_CARD,
        help=f"ALSA card number (default: {acoustic_probe.ALSA_CARD})",
    )
    parser.add_argument(
        "--capture-dev",
        type=int,
        default=acoustic_probe.ALSA_CAPTURE_DEV,
        help=f"ALSA capture PCM device number (default: {acoustic_probe.ALSA_CAPTURE_DEV})",
    )
    parser.add_argument(
        "--play-dev",
        type=int,
        default=None,
        help="Optional ALSA playback PCM device number for tinyplay -d",
    )
    parser.add_argument("--alsa-lock", default=ALSA_LOCK, help="Shared ALSA lock path")
    parser.add_argument("--lockfile", default=DEFAULT_LOCK_FILE, help="Lab instance lock path")
    parser.add_argument(
        "--report",
        default=DEFAULT_SWEEP_REPORT_PATH,
        help=f"Output sweep report JSON path (default: {DEFAULT_SWEEP_REPORT_PATH})",
    )
    parser.add_argument(
        "--jsonl",
        default=DEFAULT_EVENTS_JSONL_PATH,
        help=f"Rotating JSONL log path (default: {DEFAULT_EVENTS_JSONL_PATH})",
    )
    parser.add_argument(
        "--max-jsonl-bytes",
        type=int,
        default=DEFAULT_STORAGE_CAP_BYTES,
        help=f"Rotating JSONL byte cap (default: {DEFAULT_STORAGE_CAP_BYTES})",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    acoustic_probe.install_signal_handlers()
    acoustic_probe.reset_stop_flag()
    args = parse_args(argv)

    window_s = _bound_window(args.window)
    raw_rate_tokens = [x.strip() for x in args.rates.split(",") if x.strip()]
    if not raw_rate_tokens:
        raise ValueError("--rates must specify at least one positive integer sample rate")
    parsed_rates: List[int] = []
    for token in raw_rate_tokens:
        try:
            rate_int = int(token)
        except ValueError as exc:
            raise ValueError(f"--rates contains invalid sample rate: {token!r}") from exc
        rate_val = as_positive_int(rate_int)
        if rate_val is None:
            raise ValueError(f"--rates values must be positive integers, got {token!r}")
        parsed_rates.append(rate_val)
    rates = tuple(parsed_rates)

    start_hz = as_finite_number(args.start_hz)
    if start_hz is None or start_hz <= 0.0:
        raise ValueError(f"--start-hz must be a finite positive number, got {args.start_hz!r}")
    end_hz = as_finite_number(args.end_hz)
    if end_hz is None or end_hz <= 0.0:
        raise ValueError(f"--end-hz must be a finite positive number, got {args.end_hz!r}")
    if start_hz > end_hz:
        raise ValueError(f"--start-hz ({start_hz}) must be <= --end-hz ({end_hz})")
    step_hz = as_finite_number(args.step_hz)
    if step_hz is None or step_hz <= 0.0:
        raise ValueError(f"--step-hz must be a finite positive number, got {args.step_hz!r}")

    step = max(100.0, step_hz)
    freqs: List[float] = []
    cur = start_hz
    while cur <= end_hz + 1e-6:
        freqs.append(cur)
        next_cur = cur + step
        if next_cur <= cur:
            break
        cur = next_cur

    result = run_hf_sweep(
        rates=rates,
        freqs_hz=freqs,
        window_s=window_s,
        tinycap_bin=args.tinycap,
        tinyplay_bin=args.tinyplay,
        alsa_lock=args.alsa_lock,
        lock_file=args.lockfile,
        report_path=args.report,
        jsonl_path=args.jsonl,
        max_jsonl_bytes=args.max_jsonl_bytes,
        card=args.card,
        capture_dev=args.capture_dev,
        play_dev=args.play_dev,
    )
    sys.stdout.write(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
