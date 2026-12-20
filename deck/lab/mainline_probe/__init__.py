"""Isolated lk2nd RAM-boot probe, TB-X704V DTS draft, and LTE parity gate.

This lab package lives strictly under ``deck/lab/mainline_probe/`` and is
gated behind ``DECK_LAB_MAINLINE_PROBE=1``. It reuses ``LabInstanceLock``,
``RotatingJsonlWriter``, and ``lab_runtime_dir`` from ``deck/lab/runtime.py``
and never modifies production ``boot/10-a506-zap-pil.sh``,
``boot/patch-boot-adb-keys.sh``, ``deck/deck_watchdog.sh``,
``deck/rf_collector.py``, ``deck/amap_es56.js``, ``deck/index.html``,
``/dev/diag`` consumers, or ``:8400`` listeners.

Guardrails:
- HARDWARE FEASIBILITY FIRST: Never claim ``lk2nd``, ``NT51021B``, or
  ``wcn36xx`` work on TB-X704V until real on-device logs are captured.
- ZERO FLASH WRITES: Only ``fastboot boot`` in volatile RAM is permitted;
  ``fastboot flash``, ``fastboot erase``, and ``misc`` partition writes are
  strictly rejected.
- ZERO-MOCK: Report explicit ``STANDBY`` with a specific reason code whenever
  opt-in is unset, ``fastboot`` is missing, no device is attached, local images
  or checksums are missing, or live QMI observations are unavailable.
- OFFLINE-FIRST: Python 3 standard library only; zero network calls.
- SELF-HEALING: Bounded JSONL logs and ``LabInstanceLock`` flock recovery.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

try:
    from deck.lab.runtime import (
        LabInstanceLock,
        LockContentionError,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        lab_runtime_dir,
        lab_runtime_path,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _lab_dir not in sys.path:
        sys.path.append(_lab_dir)
    from runtime import (  # type: ignore
        LabInstanceLock,
        LockContentionError,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        lab_runtime_dir,
        lab_runtime_path,
    )

MODULE_NAME = "mainline_probe"
ENV_OPT_IN = "DECK_LAB_MAINLINE_PROBE"

PACKAGE_DIR = Path(__file__).resolve().parent
DTS_DRAFT_PATH = PACKAGE_DIR / "msm8953-lenovo-tb-x704v.dts"
PANEL_MANIFEST_PATH = PACKAGE_DIR / "nt51021b_panel_manifest.json"

DEFAULT_LOG_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB bounded probe log cap
DEFAULT_LOG_BACKUPS = 2

# High-level statuses
STATUS_OK = "OK"
STATUS_STANDBY = "STANDBY"
STATUS_FAIL = "FAIL"

# Explicit ZERO-MOCK standby reason codes
STANDBY_OPT_IN_REQUIRED = "STANDBY_OPT_IN_REQUIRED"
STANDBY_FASTBOOT_MISSING = "STANDBY_FASTBOOT_MISSING"
STANDBY_NO_DEVICE = "STANDBY_NO_DEVICE"
STANDBY_IMAGE_MISSING = "STANDBY_IMAGE_MISSING"
STANDBY_CHECKSUM_MISSING = "STANDBY_CHECKSUM_MISSING"
STANDBY_NO_LIVE_QMI_OBSERVATION = "STANDBY_NO_LIVE_QMI_OBSERVATION"
STANDBY_DTS_DUMP_MISSING = "STANDBY_DTS_DUMP_MISSING"
STANDBY_MISSING_GATE_EVIDENCE = "STANDBY_MISSING_GATE_EVIDENCE"
STANDBY_GATES_INCOMPLETE = "STANDBY_GATES_INCOMPLETE"

# Explicit failure / verdict codes
FAIL_FORBIDDEN_COMMAND = "FAIL_FORBIDDEN_COMMAND"
FAIL_UNSAFE_IMAGE_PATH = "FAIL_UNSAFE_IMAGE_PATH"
FAIL_UNSAFE_INPUT_PATH = "FAIL_UNSAFE_INPUT_PATH"
FAIL_CHECKSUM_MISMATCH = "FAIL_CHECKSUM_MISMATCH"
FAIL_FASTBOOT_ERROR = "FAIL_FASTBOOT_ERROR"
FAIL_ARTIFACT_VALIDATION = "FAIL_ARTIFACT_VALIDATION"
FAIL_DTS_INGEST = "FAIL_DTS_INGEST"
FAIL_FORBIDDEN_FLASH_DETECTED = "FAIL_FORBIDDEN_FLASH_DETECTED"
FAIL_BOOT_VERIFICATION = "FAIL_BOOT_VERIFICATION"

# LTE parity gate verdicts
VERDICT_STANDBY = "STANDBY"
VERDICT_PASS_QMI_AND_DIAG_PARITY = "PASS_QMI_AND_DIAG_PARITY"
VERDICT_PASS_QMI_ONLY_WAIVED = "PASS_QMI_ONLY_WAIVED"
VERDICT_FAIL_DIAG_GAP_BLOCKING = "FAIL_DIAG_GAP_BLOCKING"
VERDICT_FAIL_QMI_FIELDS_INCOMPLETE = "FAIL_QMI_FIELDS_INCOMPLETE"

__all__ = [
    "DEFAULT_LOG_BACKUPS",
    "DEFAULT_LOG_MAX_BYTES",
    "DTS_DRAFT_PATH",
    "ENV_OPT_IN",
    "FAIL_ARTIFACT_VALIDATION",
    "FAIL_BOOT_VERIFICATION",
    "FAIL_CHECKSUM_MISMATCH",
    "FAIL_DTS_INGEST",
    "FAIL_FASTBOOT_ERROR",
    "FAIL_FORBIDDEN_COMMAND",
    "FAIL_FORBIDDEN_FLASH_DETECTED",
    "FAIL_UNSAFE_IMAGE_PATH",
    "FAIL_UNSAFE_INPUT_PATH",
    "LabInstanceLock",
    "LockContentionError",
    "MODULE_NAME",
    "PACKAGE_DIR",
    "PANEL_MANIFEST_PATH",
    "RotatingJsonlWriter",
    "STANDBY_CHECKSUM_MISSING",
    "STANDBY_DTS_DUMP_MISSING",
    "STANDBY_FASTBOOT_MISSING",
    "STANDBY_GATES_INCOMPLETE",
    "STANDBY_IMAGE_MISSING",
    "STANDBY_LOCK_CONTENDED",
    "STANDBY_MISSING_GATE_EVIDENCE",
    "STANDBY_NO_DEVICE",
    "STANDBY_NO_LIVE_QMI_OBSERVATION",
    "STANDBY_OPT_IN_REQUIRED",
    "STATUS_FAIL",
    "STATUS_OK",
    "STATUS_STANDBY",
    "VERDICT_FAIL_DIAG_GAP_BLOCKING",
    "VERDICT_FAIL_QMI_FIELDS_INCOMPLETE",
    "VERDICT_PASS_QMI_AND_DIAG_PARITY",
    "VERDICT_PASS_QMI_ONLY_WAIVED",
    "VERDICT_STANDBY",
    "lab_runtime_dir",
    "lab_runtime_path",
]
