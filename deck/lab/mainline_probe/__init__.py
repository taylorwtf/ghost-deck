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
        DEFAULT_MAX_JSON_READ_BYTES,
        FILE_READ_ERROR,
        FILE_READ_MISSING,
        FILE_READ_OK,
        FILE_READ_UNSAFE_PATH,
        FileReadBytesResult,
        FileReadTextResult,
        LabInstanceLock,
        LockContentionError,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        UnsafeFilePathError,
        lab_runtime_dir,
        lab_runtime_path,
        open_regular_file_stream,
        read_regular_file_bytes_with_status,
        read_regular_file_text_with_status,
        write_json_atomic,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _lab_dir not in sys.path:
        sys.path.append(_lab_dir)
    from runtime import (  # type: ignore
        DEFAULT_MAX_JSON_READ_BYTES,
        FILE_READ_ERROR,
        FILE_READ_MISSING,
        FILE_READ_OK,
        FILE_READ_UNSAFE_PATH,
        FileReadBytesResult,
        FileReadTextResult,
        LabInstanceLock,
        LockContentionError,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        UnsafeFilePathError,
        lab_runtime_dir,
        lab_runtime_path,
        open_regular_file_stream,
        read_regular_file_bytes_with_status,
        read_regular_file_text_with_status,
        write_json_atomic,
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
STANDBY_ADB_MISSING = "STANDBY_ADB_MISSING"
STANDBY_NO_DEVICE = "STANDBY_NO_DEVICE"
STANDBY_IMAGE_MISSING = "STANDBY_IMAGE_MISSING"
STANDBY_CHECKSUM_MISSING = "STANDBY_CHECKSUM_MISSING"
STANDBY_NO_LIVE_QMI_OBSERVATION = "STANDBY_NO_LIVE_QMI_OBSERVATION"
STANDBY_PRIOR_STAGE_HALTED = "STANDBY_PRIOR_STAGE_HALTED"

# Explicit failure / verdict codes
FAIL_FORBIDDEN_COMMAND = "FAIL_FORBIDDEN_COMMAND"
FAIL_UNSAFE_IMAGE_PATH = "FAIL_UNSAFE_IMAGE_PATH"
FAIL_CHECKSUM_MISMATCH = "FAIL_CHECKSUM_MISMATCH"
FAIL_FASTBOOT_ERROR = "FAIL_FASTBOOT_ERROR"
FAIL_ADB_ERROR = "FAIL_ADB_ERROR"
FAIL_ARTIFACT_VALIDATION = "FAIL_ARTIFACT_VALIDATION"
FAIL_QMI_OBSERVATION_INVALID = "FAIL_QMI_OBSERVATION_INVALID"
FAIL_STAGE1_REENUM_TIMEOUT = "FAIL_STAGE1_REENUM_TIMEOUT"
FAIL_LK2ND_BANNER_MISSING = "FAIL_LK2ND_BANNER_MISSING"
FAIL_STAGE2_CAPTURE_TIMEOUT = "FAIL_STAGE2_CAPTURE_TIMEOUT"
FAIL_STAGE2_LOG_CAPTURE_ERROR = "FAIL_STAGE2_LOG_CAPTURE_ERROR"
FAIL_STAGE2_SIGNAL_INCOMPLETE = "FAIL_STAGE2_SIGNAL_INCOMPLETE"
FAIL_STAGE3_ROLLBACK_TIMEOUT = "FAIL_STAGE3_ROLLBACK_TIMEOUT"
FAIL_STAGE3_ROLLBACK_UNHEALTHY = "FAIL_STAGE3_ROLLBACK_UNHEALTHY"
FAIL_BUNDLE_WRITE_ERROR = "FAIL_BUNDLE_WRITE_ERROR"

# LTE parity gate verdicts
VERDICT_STANDBY = "STANDBY"
VERDICT_PASS_QMI_AND_DIAG_PARITY = "PASS_QMI_AND_DIAG_PARITY"
VERDICT_PASS_QMI_ONLY_WAIVED = "PASS_QMI_ONLY_WAIVED"
VERDICT_FAIL_DIAG_GAP_BLOCKING = "FAIL_DIAG_GAP_BLOCKING"
VERDICT_FAIL_QMI_FIELDS_INCOMPLETE = "FAIL_QMI_FIELDS_INCOMPLETE"

__all__ = [
    "DEFAULT_LOG_BACKUPS",
    "DEFAULT_LOG_MAX_BYTES",
    "DEFAULT_MAX_JSON_READ_BYTES",
    "DTS_DRAFT_PATH",
    "ENV_OPT_IN",
    "FAIL_ADB_ERROR",
    "FAIL_ARTIFACT_VALIDATION",
    "FAIL_BUNDLE_WRITE_ERROR",
    "FAIL_CHECKSUM_MISMATCH",
    "FAIL_FASTBOOT_ERROR",
    "FAIL_FORBIDDEN_COMMAND",
    "FAIL_LK2ND_BANNER_MISSING",
    "FAIL_QMI_OBSERVATION_INVALID",
    "FAIL_STAGE1_REENUM_TIMEOUT",
    "FAIL_STAGE2_CAPTURE_TIMEOUT",
    "FAIL_STAGE2_LOG_CAPTURE_ERROR",
    "FAIL_STAGE2_SIGNAL_INCOMPLETE",
    "FAIL_STAGE3_ROLLBACK_TIMEOUT",
    "FAIL_STAGE3_ROLLBACK_UNHEALTHY",
    "FAIL_UNSAFE_IMAGE_PATH",
    "FILE_READ_ERROR",
    "FILE_READ_MISSING",
    "FILE_READ_OK",
    "FILE_READ_UNSAFE_PATH",
    "FileReadBytesResult",
    "FileReadTextResult",
    "LabInstanceLock",
    "LockContentionError",
    "MODULE_NAME",
    "PACKAGE_DIR",
    "PANEL_MANIFEST_PATH",
    "RotatingJsonlWriter",
    "STANDBY_ADB_MISSING",
    "STANDBY_CHECKSUM_MISSING",
    "STANDBY_FASTBOOT_MISSING",
    "STANDBY_IMAGE_MISSING",
    "STANDBY_LOCK_CONTENDED",
    "STANDBY_NO_DEVICE",
    "STANDBY_NO_LIVE_QMI_OBSERVATION",
    "STANDBY_OPT_IN_REQUIRED",
    "STANDBY_PRIOR_STAGE_HALTED",
    "STATUS_FAIL",
    "STATUS_OK",
    "STATUS_STANDBY",
    "UnsafeFilePathError",
    "VERDICT_FAIL_DIAG_GAP_BLOCKING",
    "VERDICT_FAIL_QMI_FIELDS_INCOMPLETE",
    "VERDICT_PASS_QMI_AND_DIAG_PARITY",
    "VERDICT_PASS_QMI_ONLY_WAIVED",
    "VERDICT_STANDBY",
    "lab_runtime_dir",
    "lab_runtime_path",
    "open_regular_file_stream",
    "read_regular_file_bytes_with_status",
    "read_regular_file_text_with_status",
    "write_json_atomic",
]
