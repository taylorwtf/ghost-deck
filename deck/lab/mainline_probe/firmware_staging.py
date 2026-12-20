"""Read-only GPU PIL firmware staging verification helper for Adreno 506 (a506_zap).

Reconciles the squashed mainline firmware path in ``msm8953-lenovo-tb-x704v.dts``
(``qcom/msm8953/a506_zap.mbn``) with the split PIL segments confirmed in
``boot/10-a506-zap-pil.sh:L27`` (``a506_zap.mdt``, ``.b00``, ``.b01``, ``.b02``).

Never copies or commits firmware blobs inside the Git tree; only inspects
operator-staged directories outside ``deck/lab/mainline_probe/`` and prints
exact ``pil-squasher`` instructions when squashing is needed.
"""

from __future__ import annotations

import hashlib
import re
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from . import (
    DTS_DRAFT_PATH,
    FAIL_UNSAFE_STAGING_PATH,
    PACKAGE_DIR,
    STANDBY_FIRMWARE_NOT_STAGED,
    STANDBY_SQUASH_REQUIRED,
    STATUS_FAIL,
    STATUS_OK,
    STATUS_STANDBY,
)
from .artifacts import parse_dts_tree

A506_ZAP_SPLIT_SEGMENTS = (
    "a506_zap.mdt",
    "a506_zap.b00",
    "a506_zap.b01",
    "a506_zap.b02",
)

DEFAULT_MAINLINE_FIRMWARE_RELPATH = "qcom/msm8953/a506_zap.mbn"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _is_inside_package_dir(target: Path) -> bool:
    try:
        target.resolve().relative_to(PACKAGE_DIR.resolve())
        return True
    except ValueError:
        return False


def _extract_dts_zap_firmware_name(dts_path: Path) -> str:
    if not dts_path.is_file():
        return DEFAULT_MAINLINE_FIRMWARE_RELPATH
    tree = parse_dts_tree(dts_path.read_text(encoding="utf-8"))
    for node in tree:
        if node.is_override and node.label == "gpu":
            for child in node.children:
                if child.name == "zap-shader":
                    fw_prop = child.properties.get("firmware-name", "")
                    m = re.search(r'"([^"]+)"', fw_prop)
                    if m:
                        return m.group(1)
    return DEFAULT_MAINLINE_FIRMWARE_RELPATH


def check_a506_zap_staging(
    *,
    split_dir: Optional[Union[str, Path]] = None,
    squashed_dir: Optional[Union[str, Path]] = None,
    dts_path: Optional[Union[str, Path]] = None,
    pil_squasher_bin: str = "pil-squasher",
) -> Dict[str, Any]:
    """Read-only verification of operator-staged a506_zap split/squashed firmware."""
    resolved_dts = Path(dts_path) if dts_path is not None else DTS_DRAFT_PATH
    dts_fw_relpath = _extract_dts_zap_firmware_name(resolved_dts)
    pil_squasher_path = shutil.which(pil_squasher_bin)

    for label, raw_dir in (("split_dir", split_dir), ("squashed_dir", squashed_dir)):
        if raw_dir is None:
            continue
        candidate = Path(raw_dir)
        if candidate.is_symlink():
            return {
                "status": STATUS_FAIL,
                "reason": FAIL_UNSAFE_STAGING_PATH,
                "detail": f"Staging {label} must not be a symlink: {candidate}",
                "dts_firmware_name": dts_fw_relpath,
            }
        if _is_inside_package_dir(candidate):
            return {
                "status": STATUS_FAIL,
                "reason": FAIL_UNSAFE_STAGING_PATH,
                "detail": (
                    f"Refusing to stage proprietary firmware inside Git package directory "
                    f"({PACKAGE_DIR}): {candidate}"
                ),
                "dts_firmware_name": dts_fw_relpath,
            }

    # 1. Check squashed .mbn output if squashed_dir provided
    squashed_info: Dict[str, Any] = {
        "checked": False,
        "ready": False,
        "path": None,
        "sha256": None,
        "bytes": 0,
    }
    if squashed_dir is not None:
        sq_root = Path(squashed_dir)
        squashed_info["checked"] = True
        candidates = [
            sq_root / dts_fw_relpath,
            sq_root / Path(dts_fw_relpath).name,
        ]
        for cand in candidates:
            if cand.is_symlink():
                return {
                    "status": STATUS_FAIL,
                    "reason": FAIL_UNSAFE_STAGING_PATH,
                    "detail": f"Squashed firmware path must not be a symlink: {cand}",
                    "dts_firmware_name": dts_fw_relpath,
                }
            if cand.is_file() and cand.stat().st_size > 0:
                squashed_info.update(
                    {
                        "ready": True,
                        "path": str(cand),
                        "sha256": _sha256_file(cand),
                        "bytes": cand.stat().st_size,
                    }
                )
                break

    # 2. Check split PIL segments if split_dir provided
    split_info: Dict[str, Any] = {
        "checked": False,
        "all_present": False,
        "present": {},
        "missing": list(A506_ZAP_SPLIT_SEGMENTS),
    }
    if split_dir is not None:
        sp_root = Path(split_dir)
        split_info["checked"] = True
        present: Dict[str, Dict[str, Any]] = {}
        missing: List[str] = []
        for seg in A506_ZAP_SPLIT_SEGMENTS:
            seg_path = sp_root / seg
            if seg_path.is_symlink():
                return {
                    "status": STATUS_FAIL,
                    "reason": FAIL_UNSAFE_STAGING_PATH,
                    "detail": f"Split PIL segment must not be a symlink: {seg_path}",
                    "dts_firmware_name": dts_fw_relpath,
                }
            if seg_path.is_file() and seg_path.stat().st_size > 0:
                present[seg] = {
                    "path": str(seg_path),
                    "bytes": seg_path.stat().st_size,
                    "sha256": _sha256_file(seg_path),
                }
            else:
                missing.append(seg)
        split_info["present"] = present
        split_info["missing"] = missing
        split_info["all_present"] = len(missing) == 0

    out_dir_hint = str(squashed_dir) if squashed_dir is not None else "/tmp/tb-x704v-firmware"
    split_dir_hint = str(split_dir) if split_dir is not None else "/tmp/tb-x704v-pil-split"
    squasher_cmd = (
        f"mkdir -p {Path(out_dir_hint) / Path(dts_fw_relpath).parent} && "
        f"{pil_squasher_bin} {Path(out_dir_hint) / dts_fw_relpath} "
        f"{Path(split_dir_hint) / 'a506_zap.mdt'}"
    )

    if squashed_info["ready"]:
        return {
            "status": STATUS_OK,
            "reason": "SQUASHED_FIRMWARE_READY",
            "dts_firmware_name": dts_fw_relpath,
            "pil_squasher_available": pil_squasher_path is not None,
            "squashed": squashed_info,
            "split": split_info,
            "pil_squasher_command": squasher_cmd,
            "detail": (
                f"Squashed mainline GPU firmware ready at {squashed_info['path']} "
                f"(matches DTS firmware-name '{dts_fw_relpath}')."
            ),
        }

    if split_info["all_present"]:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_SQUASH_REQUIRED,
            "dts_firmware_name": dts_fw_relpath,
            "pil_squasher_available": pil_squasher_path is not None,
            "squashed": squashed_info,
            "split": split_info,
            "pil_squasher_command": squasher_cmd,
            "detail": (
                "All 4 split PIL segments (a506_zap.mdt, .b00, .b01, .b02) are present, "
                f"but mainline DTS expects squashed '{dts_fw_relpath}'. "
                "Run pil-squasher outside Git before RAM-boot."
            ),
        }

    return {
        "status": STATUS_STANDBY,
        "reason": STANDBY_FIRMWARE_NOT_STAGED,
        "dts_firmware_name": dts_fw_relpath,
        "pil_squasher_available": pil_squasher_path is not None,
        "squashed": squashed_info,
        "split": split_info,
        "pil_squasher_command": squasher_cmd,
        "detail": (
            f"a506_zap firmware not staged outside Git. Pull split segments "
            f"({', '.join(A506_ZAP_SPLIT_SEGMENTS)}) from /firmware/image and "
            f"squash to '{dts_fw_relpath}' using pil-squasher."
        ),
    }
