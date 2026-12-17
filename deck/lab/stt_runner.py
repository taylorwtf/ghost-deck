#!/usr/bin/env python3
"""Offline ARM64 NEON whisper.cpp (tiny int8) STT wrapper for Ghost Deck lab.

Consumes real 16 kHz mono 16-bit PCM WAV files recorded by ``deck/talk_ptt.py``
under ``/data/local/talk/``. Verifies local quantized model weights via SHA-256,
pins CPU threads (2-4), enforces nice priority + 150 MB RSS cap + timeout, and
makes zero outbound network calls. Reports explicit STANDBY or UNAVAILABLE when
inputs, model weights, or whisper.cpp binaries are missing (never mocks).
"""

import argparse
import glob
import json
import os
import shutil
import sys
import tempfile
import time
import wave

LAB_DIR = os.path.dirname(os.path.abspath(__file__))
if LAB_DIR not in sys.path:
    sys.path.insert(0, LAB_DIR)

from runtime import (  # noqa: E402
    DEFAULT_MAX_RSS_MB,
    DEFAULT_NICE,
    DEFAULT_THREADS,
    DEFAULT_TIMEOUT_S,
    clamp_threads,
    read_mem_available_mb,
    run_guarded_subprocess,
    verify_file_sha256,
)

DEFAULT_TALK_DIR = "/data/local/talk"
DEFAULT_MODELS_DIR = os.path.join(LAB_DIR, "models")
DEFAULT_CHECKSUMS_PATH = os.path.join(DEFAULT_MODELS_DIR, "checksums.sha256")
DEFAULT_MODEL_NAMES = ("ggml-tiny.en-q8_0.bin", "ggml-tiny-q8_0.bin")
EXPECTED_SAMPLE_RATE = 16000
EXPECTED_CHANNELS = 1
EXPECTED_SAMPLE_WIDTH = 2  # 16-bit PCM


def find_latest_wav(talk_dir=DEFAULT_TALK_DIR):
    """Find the most recently modified talk_*.wav (or *.wav) clip in talk_dir."""
    if not talk_dir or not os.path.isdir(talk_dir):
        return None
    candidates = glob.glob(os.path.join(talk_dir, "talk_*.wav"))
    if not candidates:
        candidates = glob.glob(os.path.join(talk_dir, "*.wav"))
    if not candidates:
        return None
    candidates.sort(key=lambda p: (os.path.getmtime(p), p), reverse=True)
    return candidates[0]


def inspect_wav(wav_path):
    """Validate that wav_path is a non-empty 16 kHz mono 16-bit PCM WAV file."""
    if not wav_path or not os.path.isfile(wav_path):
        return {
            "status": "STANDBY",
            "reason": f"WAV clip not found: {wav_path}",
            "path": wav_path,
            "bytes": 0,
        }
    size = os.path.getsize(wav_path)
    if size <= 44:
        return {
            "status": "UNAVAILABLE",
            "reason": f"WAV clip is empty or truncated ({size} bytes): {wav_path}",
            "path": wav_path,
            "bytes": size,
        }
    try:
        with wave.open(wav_path, "rb") as wf:
            channels = wf.getnchannels()
            sample_width = wf.getsampwidth()
            sample_rate = wf.getframerate()
            nframes = wf.getnframes()
            comptype = wf.getcomptype()
    except (wave.Error, EOFError, OSError) as exc:
        return {
            "status": "UNAVAILABLE",
            "reason": f"invalid WAV file ({exc}): {wav_path}",
            "path": wav_path,
            "bytes": size,
        }

    duration_s = round(nframes / float(sample_rate), 3) if sample_rate > 0 else 0.0
    meta = {
        "path": wav_path,
        "bytes": size,
        "channels": channels,
        "sample_width": sample_width,
        "sample_rate": sample_rate,
        "nframes": nframes,
        "duration_s": duration_s,
        "comptype": comptype,
    }
    if nframes <= 0:
        return {"status": "UNAVAILABLE", "reason": "WAV clip contains 0 audio frames", **meta}
    if comptype != "NONE":
        return {"status": "UNAVAILABLE", "reason": f"unsupported WAV compression {comptype} (expected PCM)", **meta}
    if sample_rate != EXPECTED_SAMPLE_RATE or channels != EXPECTED_CHANNELS or sample_width != EXPECTED_SAMPLE_WIDTH:
        return {
            "status": "UNAVAILABLE",
            "reason": (
                f"WAV format mismatch: got {sample_rate}Hz/{channels}ch/{sample_width * 8}bit, "
                f"expected 16000Hz/1ch/16bit (deck/talk_ptt.py format)"
            ),
            **meta,
        }
    return {"status": "OK", "reason": "ok", **meta}


def resolve_whisper_bin(explicit_bin=None):
    """Locate a local ARM64 NEON whisper.cpp CLI binary without network calls."""
    candidates = []
    if explicit_bin:
        candidates.append(explicit_bin)
    env_bin = os.environ.get("DECK_LAB_WHISPER_BIN", "").strip()
    if env_bin:
        candidates.append(env_bin)
    candidates.extend(
        [
            os.path.join(LAB_DIR, "bin", "whisper-cli"),
            os.path.join(LAB_DIR, "bin", "main"),
            shutil.which("whisper-cli"),
            shutil.which("whisper-cpp"),
        ]
    )
    for cand in candidates:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def resolve_model_path(explicit_model=None):
    """Locate a local quantized whisper.cpp tiny int8 model file on disk."""
    if explicit_model:
        return explicit_model
    env_model = os.environ.get("DECK_LAB_WHISPER_MODEL", "").strip()
    if env_model:
        return env_model
    for name in DEFAULT_MODEL_NAMES:
        cand = os.path.join(DEFAULT_MODELS_DIR, name)
        if os.path.isfile(cand):
            return cand
    return os.path.join(DEFAULT_MODELS_DIR, DEFAULT_MODEL_NAMES[0])


def _parse_whisper_output(json_path, stdout_text):
    """Extract transcript text and segments from whisper.cpp JSON output or stdout."""
    segments = []
    if json_path and os.path.isfile(json_path):
        try:
            with open(json_path, "r", encoding="utf-8", errors="replace") as fh:
                payload = json.load(fh)
            for item in payload.get("transcription") or []:
                text = (item.get("text") or "").strip()
                if text:
                    ts = item.get("timestamps") or {}
                    segments.append(
                        {
                            "from": ts.get("from"),
                            "to": ts.get("to"),
                            "text": text,
                        }
                    )
            transcript = " ".join(s["text"] for s in segments).strip()
            return transcript, segments
        except (OSError, ValueError, TypeError):
            pass

    lines = [ln.strip() for ln in (stdout_text or "").splitlines() if ln.strip()]
    transcript = " ".join(lines).strip()
    return transcript, segments


def transcribe_wav(
    wav_path=None,
    *,
    talk_dir=DEFAULT_TALK_DIR,
    model_path=None,
    model_sha256=None,
    checksums_path=DEFAULT_CHECKSUMS_PATH,
    whisper_bin=None,
    threads=DEFAULT_THREADS,
    nice_value=DEFAULT_NICE,
    max_rss_mb=DEFAULT_MAX_RSS_MB,
    timeout_s=DEFAULT_TIMEOUT_S,
):
    """Run offline whisper.cpp transcription on a real 16 kHz mono WAV clip."""
    pinned_threads = clamp_threads(threads)
    resolved_wav = wav_path or find_latest_wav(talk_dir)
    resolved_model = resolve_model_path(model_path)
    resolved_bin = resolve_whisper_bin(whisper_bin)

    base = {
        "ts": time.strftime("%FT%T%z"),
        "engine": "whisper.cpp",
        "offline": True,
        "network_calls": 0,
        "transcript": None,
        "segments": [],
        "wav": {"path": resolved_wav},
        "model": {"path": resolved_model, "sha256": None, "checksum_verified": False},
        "binary": resolved_bin,
        "metrics": {
            "wall_clock_ms": 0.0,
            "peak_rss_kb": 0,
            "peak_rss_mb": 0.0,
            "rss_limit_mb": float(max_rss_mb),
            "mem_available_mb": read_mem_available_mb(),
            "threads": pinned_threads,
            "nice": int(nice_value),
            "network_calls": 0,
        },
    }

    if not resolved_wav:
        base["status"] = "STANDBY"
        base["reason"] = f"no WAV clips found in {talk_dir}"
        return base

    wav_info = inspect_wav(resolved_wav)
    base["wav"] = {k: v for k, v in wav_info.items() if k not in ("status", "reason")}
    if wav_info["status"] != "OK":
        base["status"] = wav_info["status"]
        base["reason"] = wav_info["reason"]
        return base

    if not resolved_model or not os.path.isfile(resolved_model):
        base["status"] = "STANDBY"
        base["reason"] = f"local quantized whisper model not found: {resolved_model}"
        return base

    chk = verify_file_sha256(
        resolved_model,
        expected_sha256=model_sha256,
        manifest_path=checksums_path,
    )
    base["model"] = {
        "path": resolved_model,
        "sha256": chk["actual_sha256"],
        "expected_sha256": chk["expected_sha256"],
        "checksum_verified": chk["verified"],
    }
    if not chk["verified"]:
        base["status"] = "UNAVAILABLE"
        base["reason"] = f"model verification failed: {chk['reason']}"
        return base

    if not resolved_bin:
        base["status"] = "UNAVAILABLE"
        base["reason"] = (
            "local whisper.cpp binary not found (expected deck/lab/bin/whisper-cli, "
            "deck/lab/bin/main, or --whisper-bin)"
        )
        return base

    with tempfile.TemporaryDirectory(prefix="deck_lab_stt_") as tmpdir:
        out_prefix = os.path.join(tmpdir, "transcript")
        cmd = [
            resolved_bin,
            "-m",
            resolved_model,
            "-f",
            resolved_wav,
            "-t",
            str(pinned_threads),
            "-oj",
            "-of",
            out_prefix,
        ]
        run_res = run_guarded_subprocess(
            cmd,
            max_rss_mb=max_rss_mb,
            timeout_s=timeout_s,
            nice_value=nice_value,
            threads=pinned_threads,
        )
        base["metrics"] = {
            "wall_clock_ms": run_res["wall_clock_ms"],
            "peak_rss_kb": run_res["peak_rss_kb"],
            "peak_rss_mb": run_res["peak_rss_mb"],
            "rss_limit_mb": float(max_rss_mb),
            "rss_limit_exceeded": run_res["rss_limit_exceeded"],
            "timed_out": run_res["timed_out"],
            "mem_available_mb": read_mem_available_mb(),
            "threads": run_res["threads"],
            "nice": run_res["nice"],
            "network_calls": 0,
        }
        if run_res["status"] != "OK":
            base["status"] = run_res["status"]
            detail = (run_res["stderr"] or "").strip()[:300]
            base["reason"] = f"whisper.cpp exited with {run_res['status']} (rc={run_res['returncode']}): {detail}"
            return base

        transcript, segments = _parse_whisper_output(out_prefix + ".json", run_res["stdout"])
        base["status"] = "OK"
        base["reason"] = "ok"
        base["transcript"] = transcript
        base["segments"] = segments
        return base


def build_arg_parser():
    p = argparse.ArgumentParser(description="Offline ARM64 whisper.cpp STT runner (Ghost Deck lab)")
    p.add_argument("--wav", default=None, help="Path to 16 kHz mono 16-bit PCM WAV clip")
    p.add_argument("--latest", action="store_true", help="Use most recent WAV clip in --talk-dir")
    p.add_argument("--talk-dir", default=DEFAULT_TALK_DIR, help="Directory with talk_*.wav clips")
    p.add_argument("--model", default=None, help="Path to local quantized ggml-tiny*.bin model")
    p.add_argument("--model-sha256", default=None, help="Expected hex SHA-256 of model weights")
    p.add_argument("--checksums", default=DEFAULT_CHECKSUMS_PATH, help="Path to checksums.sha256 manifest")
    p.add_argument("--whisper-bin", default=None, help="Path to local whisper-cli/main binary")
    p.add_argument("--threads", type=int, default=DEFAULT_THREADS, help="CPU worker threads (clamped 2-4)")
    p.add_argument("--nice", type=int, default=DEFAULT_NICE, help="Process nice priority (0-19)")
    p.add_argument("--max-rss-mb", type=float, default=DEFAULT_MAX_RSS_MB, help="Hard RSS cap in MiB")
    p.add_argument("--timeout-s", type=float, default=DEFAULT_TIMEOUT_S, help="Per-job timeout in seconds")
    p.add_argument("--out", default=None, help="Optional output JSON file path")
    return p


def main(argv=None):
    args = build_arg_parser().parse_args(argv)
    wav_path = None if args.latest else args.wav
    result = transcribe_wav(
        wav_path=wav_path,
        talk_dir=args.talk_dir,
        model_path=args.model,
        model_sha256=args.model_sha256,
        checksums_path=args.checksums,
        whisper_bin=args.whisper_bin,
        threads=args.threads,
        nice_value=args.nice,
        max_rss_mb=args.max_rss_mb,
        timeout_s=args.timeout_s,
    )
    payload = json.dumps(result, indent=2)
    if args.out:
        out_dir = os.path.dirname(os.path.abspath(args.out))
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(payload + "\n")
    print(payload)
    return 0 if result["status"] in ("OK", "STANDBY") else 1


if __name__ == "__main__":
    sys.exit(main())
