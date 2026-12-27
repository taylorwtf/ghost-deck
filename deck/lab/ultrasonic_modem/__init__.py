"""Isolated lab package for two-stage HF characterization and half-duplex ultrasonic FSK modem.

Targets the TB-X704V deck (LineageOS 18.1 + Ubuntu 22.04 chroot) for R3 Ultrasound
Sideband R&D without modifying production services (deck_watchdog.sh, rf_collector.py,
deck_server.py, talk_ptt.py, amap_es56.js, index.html, /dev/diag, or :8400).

Guardrails:
- Explicit opt-in required: ``DECK_LAB_ULTRASONIC_MODEM=1``.
- OFFLINE-FIRST: Python 3 standard library only; zero external packages and zero network calls.
- ZERO-MOCK: emits explicit STANDBY states when opt-in is disabled, binaries are absent,
  locks are contended, sample rates fail, or HF passband is unusable.
- SELF-HEALING: bounded 1.0 to 2.0 s capture windows, SIGTERM/SIGINT handlers, guaranteed
  child reaping, and non-blocking /root/deck/alsa_pcm0c8.lock coordination with talk_ptt.py.
"""

from __future__ import annotations

import os
import sys
import time
from typing import Any, Dict, Mapping, Optional

try:
    from deck.lab.runtime import (
        DEFAULT_MAX_JSONL_BYTES,
        STANDBY_LOCK_CONTENDED,
        lab_runtime_dir,
        lab_runtime_path,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _pkg_dir = os.path.dirname(os.path.abspath(__file__))
    _lab_dir = os.path.dirname(_pkg_dir)
    _repo_root = os.path.dirname(os.path.dirname(_lab_dir))
    for _p in (_repo_root, _lab_dir):
        if _p not in sys.path:
            sys.path.append(_p)
    from deck.lab.runtime import (  # type: ignore
        DEFAULT_MAX_JSONL_BYTES,
        STANDBY_LOCK_CONTENDED,
        lab_runtime_dir,
        lab_runtime_path,
    )

MODULE_NAME = "ultrasonic_modem"
ENV_OPT_IN = "DECK_LAB_ULTRASONIC_MODEM"

TINYCAP = "/system/bin/tinycap"
TINYPLAY = "/system/bin/tinyplay"
ALSA_LOCK = "/root/deck/alsa_pcm0c8.lock"

DEFAULT_OUT_DIR = str(lab_runtime_dir(MODULE_NAME))
DEFAULT_LOCK_FILE = str(lab_runtime_path(MODULE_NAME, "ultrasonic_modem.lock"))
DEFAULT_SWEEP_REPORT_PATH = str(lab_runtime_path(MODULE_NAME, "hf_sweep_report.json"))
DEFAULT_EVENTS_JSONL_PATH = str(lab_runtime_path(MODULE_NAME, "ultrasonic_modem.jsonl"))
DEFAULT_STORAGE_CAP_BYTES = DEFAULT_MAX_JSONL_BYTES  # 10 MiB

MIN_WINDOW_S = 1.0
MAX_WINDOW_S = 2.0
DEFAULT_WINDOW_S = 1.5

STANDBY = "STANDBY"
STANDBY_OPT_IN_REQUIRED = "STANDBY_OPT_IN_REQUIRED"
STANDBY_NO_BINARY = "STANDBY_NO_BINARY"
STANDBY_ALSA_BUSY = "STANDBY_ALSA_BUSY"
STANDBY_UNSUPPORTED_RATE = "STANDBY_UNSUPPORTED_RATE"
STANDBY_HF_UNUSABLE = "STANDBY_HF_UNUSABLE"
STANDBY_HALF_DUPLEX_NO_LOOPBACK = "STANDBY_HALF_DUPLEX_NO_LOOPBACK"

UNVERIFIED_HARDWARE_ASSUMPTIONS: Dict[str, str] = {
    "codec_48khz_96khz_support": "UNVERIFIED_ON_DEVICE",
    "microphone_rolloff_above_18khz": "UNVERIFIED_ON_DEVICE",
    "speaker_rolloff_above_18khz": "UNVERIFIED_ON_DEVICE",
    "dual_mic_stereo_routing": "UNVERIFIED_ON_DEVICE",
    "concurrent_tinyplay_capture_duplex": "UNVERIFIED_ON_DEVICE",
}


def is_opt_in_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True only when ``DECK_LAB_ULTRASONIC_MODEM=1`` is explicitly set."""
    source = os.environ if env is None else env
    return source.get(ENV_OPT_IN, "").strip() == "1"


def standby_report(
    *,
    stage: str,
    status: str,
    reason: str,
    detail: str,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build a structured ZERO-MOCK standby report."""
    payload: Dict[str, Any] = {
        "ts": time.strftime("%FT%T%z"),
        "module": MODULE_NAME,
        "stage": stage,
        "status": status,
        "standby": True,
        "reason": reason,
        "detail": detail,
        "opt_in_env": ENV_OPT_IN,
        "unverified_hardware_assumptions": dict(UNVERIFIED_HARDWARE_ASSUMPTIONS),
    }
    if extra:
        payload.update(extra)
    return payload


__all__ = [
    "ALSA_LOCK",
    "DEFAULT_EVENTS_JSONL_PATH",
    "DEFAULT_LOCK_FILE",
    "DEFAULT_OUT_DIR",
    "DEFAULT_STORAGE_CAP_BYTES",
    "DEFAULT_SWEEP_REPORT_PATH",
    "DEFAULT_WINDOW_S",
    "ENV_OPT_IN",
    "MAX_WINDOW_S",
    "MIN_WINDOW_S",
    "MODULE_NAME",
    "STANDBY",
    "STANDBY_ALSA_BUSY",
    "STANDBY_HALF_DUPLEX_NO_LOOPBACK",
    "STANDBY_HF_UNUSABLE",
    "STANDBY_LOCK_CONTENDED",
    "STANDBY_NO_BINARY",
    "STANDBY_OPT_IN_REQUIRED",
    "STANDBY_UNSUPPORTED_RATE",
    "TINYCAP",
    "TINYPLAY",
    "UNVERIFIED_HARDWARE_ASSUMPTIONS",
    "is_opt_in_enabled",
    "standby_report",
]
