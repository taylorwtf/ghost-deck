"""Structured hardware feasibility matrix for Linux 7.3.0 / lk2nd on TB-X704V.

Strictly separates repository-verified hardware facts from unverified on-device
capabilities, documents the 4-point real-signal verification plan, and encodes
graduation criteria blocking production edits until on-device sign-off.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional

VERIFIED_FACTS: List[Dict[str, Any]] = [
    {
        "id": "a506_zap_pil_blobs",
        "subsystem": "gpu_pil_firmware",
        "status": "VERIFIED",
        "summary": (
            "Adreno 506 a506_zap PIL firmware segments (a506_zap.mdt, .b00, .b01, .b02) "
            "exist in /firmware/image and are verified by early-boot PIL guard."
        ),
        "evidence": [
            "boot/10-a506-zap-pil.sh:L1-L27",
            "docs/reconstruction.md:L226-L275",
        ],
    },
    {
        "id": "goodix_ts_input",
        "subsystem": "touchscreen",
        "status": "VERIFIED",
        "summary": (
            "Touchscreen binds goodix-ts on /dev/input/event1 with ABS_MT_TRACKING_ID (0x39)."
        ),
        "evidence": [
            "deck/talk_ptt.py:L4-L28",
        ],
    },
    {
        "id": "stock_fastboot_workflow",
        "subsystem": "bootloader",
        "status": "VERIFIED",
        "summary": (
            "Stock bootloader accepts fastboot protocol; existing repo tooling only "
            "covers Magisk 3.18.140 boot.img repacking and fastboot flash boot."
        ),
        "evidence": [
            "boot/patch-boot-adb-keys.sh:L166-L220",
            "docs/reconstruction.md:L21-L58",
        ],
    },
    {
        "id": "diagchar_lte_dependence",
        "subsystem": "lte_telemetry",
        "status": "VERIFIED",
        "summary": (
            "Production Ghost Deck LTE broadcast decode relies on /dev/diag (QCSuper) "
            "capturing 0xB0C0 LTE RRC OTA frames and 0xB112 PHY RSSI frames."
        ),
        "evidence": [
            "deck/lab/README.md:L5-L68",
            "deck/STAGE2_REPORT.md:L39-L70",
            "docs/reconstruction.md:L208-L224",
        ],
    },
]

UNVERIFIED_CAPABILITIES: List[Dict[str, Any]] = [
    {
        "id": "lk2nd_ram_execution",
        "subsystem": "bootloader",
        "status": "UNVERIFIED",
        "summary": (
            "Whether stock TB-X704V aboot executes prebuilt lk2nd-msm8953.img "
            "(release 23.1) cleanly from volatile RAM via 'fastboot boot' and "
            "exposes lk2nd USB fastboot/serial console."
        ),
        "required_signal": (
            "On-device capture of lk2nd USB fastboot or serial banner after "
            "'fastboot boot lk2nd-msm8953.img'."
        ),
    },
    {
        "id": "nt51021b_drm_init",
        "subsystem": "display_panel",
        "status": "UNVERIFIED",
        "summary": (
            "NT51021B WUXGA panel porch timings, MIPI DSI init commands, reset/backlight "
            "GPIOs, and mainline msm DRM connector bringup under Linux 7.3.0."
        ),
        "required_signal": (
            "Live downstream DTB extraction for nt51021b_panel_manifest.json and "
            "Linux 7.3.0 dmesg showing msm DRM panel probe."
        ),
    },
    {
        "id": "wcn36xx_enumeration",
        "subsystem": "wifi_bt",
        "status": "UNVERIFIED",
        "summary": (
            "Mainline wcn36xx Wi-Fi enumeration, firmware loading, and monitor mode "
            "capability on TB-X704V under Linux 7.3.0."
        ),
        "required_signal": (
            "Linux 7.3.0 uname -r and dmesg showing wcn36xx probe status and interface creation."
        ),
    },
    {
        "id": "qmi_vs_diag_lte_parity",
        "subsystem": "lte_telemetry",
        "status": "UNVERIFIED",
        "summary": (
            "Whether mainline QMI endpoints expose sufficient LTE cell identity, band, "
            "and signal strength fields for Ghost Deck, or whether drivers/char/diag "
            "must be backported for 0xB0C0 RRC and 0xB112 PHY frames."
        ),
        "required_signal": (
            "Live LTE parity gate report comparing captured mainline QMI fields "
            "against 0xB0C0 and 0xB112 /dev/diag telemetry."
        ),
    },
    {
        "id": "board_gpios_and_regulators",
        "subsystem": "devicetree",
        "status": "UNVERIFIED",
        "summary": (
            "Exact TB-X704V TLMM GPIO assignments, goodix-ts I2C bus/address, and "
            "pm8953/pmi8950 regulator rails/voltages vs sibling msm8953-lenovo-kuntao.dts."
        ),
        "required_signal": (
            "Read-only downstream DTB audit and Linux 7.3.0 dmesg showing pm8953 and goodix probe."
        ),
    },
]

REAL_SIGNAL_VERIFICATION_PLAN: List[Dict[str, str]] = [
    {
        "step": "1",
        "name": "lk2nd_ram_boot_banner",
        "requirement": (
            "Capture lk2nd USB fastboot or serial banner after "
            "'fastboot boot lk2nd-msm8953.img' from volatile RAM with zero flash writes."
        ),
    },
    {
        "step": "2",
        "name": "mainline_linux_dmesg",
        "requirement": (
            "Capture Linux 7.3.0 'uname -r' and 'dmesg' showing pm8953, goodix, "
            "msm DRM panel probe, and wcn36xx status."
        ),
    },
    {
        "step": "3",
        "name": "cold_reboot_lineageos_recovery",
        "requirement": (
            "Verify cold reboot returns cleanly to LineageOS 18.1 with "
            "deck_watchdog.sh, /dev/diag, and :8400 healthy with zero manual recovery."
        ),
    },
    {
        "step": "4",
        "name": "lte_parity_report",
        "requirement": (
            "Generate an LTE parity report comparing live QMI fields against "
            "0xB0C0 (RRC OTA) and 0xB112 (PHY RSSI) /dev/diag telemetry."
        ),
    },
]

GRADUATION_CRITERIA: Dict[str, Any] = {
    "all_four_real_signal_checks_required": True,
    "operator_lte_signoff_required": (
        "Operator must explicitly sign off on either QMI-only LTE telemetry "
        "or a follow-up drivers/char/diag backport."
    ),
    "blocked_production_files": [
        "deck/rf_collector.py",
        "deck/amap_es56.js",
        "deck/index.html",
        "boot/10-a506-zap-pil.sh",
        "boot/patch-boot-adb-keys.sh",
        "deck/deck_watchdog.sh",
    ],
}


def summarize_verification_readiness(
    ledger: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Summarize aggregate Step 1 to 4 readiness from the local verification ledger."""
    raw_steps: Mapping[str, Any] = {}
    if isinstance(ledger, Mapping) and isinstance(ledger.get("steps"), Mapping):
        raw_steps = ledger["steps"]

    steps_summary: List[Dict[str, Any]] = []
    ready_count = 0
    for plan_step in REAL_SIGNAL_VERIFICATION_PLAN:
        step_id = plan_step["step"]
        entry = raw_steps.get(step_id)
        if isinstance(entry, Mapping):
            is_ready = bool(entry.get("ready", False))
            status = str(entry.get("status", "PENDING"))
            reason = str(entry.get("reason", "NOT_RECORDED"))
            updated_at = entry.get("updated_at")
            evidence = dict(entry.get("evidence", {})) if isinstance(entry.get("evidence"), Mapping) else {}
        else:
            is_ready = False
            status = "PENDING"
            reason = "NOT_RECORDED"
            updated_at = None
            evidence = {}

        if is_ready:
            ready_count += 1

        steps_summary.append(
            {
                "step": step_id,
                "name": plan_step["name"],
                "requirement": plan_step["requirement"],
                "status": status,
                "ready": is_ready,
                "reason": reason,
                "updated_at": updated_at,
                "evidence": evidence,
            }
        )

    total_steps = len(REAL_SIGNAL_VERIFICATION_PLAN)
    all_ready = ready_count == total_steps and total_steps > 0
    return {
        "ready_count": ready_count,
        "total_steps": total_steps,
        "all_steps_ready": all_ready,
        "graduation_ready": all_ready,
        "ledger_updated_at": ledger.get("updated_at") if isinstance(ledger, Mapping) else None,
        "steps": steps_summary,
    }


def build_feasibility_matrix(
    ledger: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Return the complete structured hardware feasibility matrix."""
    return {
        "target_device": "Lenovo Tab 4 10 Plus (TB-X704V)",
        "target_soc": "Qualcomm MSM8953",
        "mainline_reference": {
            "kernel_repo": "msm8953-mainline/linux",
            "kernel_version": "7.3.0",
            "kernel_branch": "barni2000/7.3/develop",
            "sibling_dts": "msm8953-lenovo-kuntao.dts",
            "lk2nd_repo": "msm8916-mainline/lk2nd",
            "lk2nd_release": "23.1",
            "lk2nd_image": "lk2nd-msm8953.img",
        },
        "verified_facts": list(VERIFIED_FACTS),
        "unverified_capabilities": list(UNVERIFIED_CAPABILITIES),
        "real_signal_verification_plan": list(REAL_SIGNAL_VERIFICATION_PLAN),
        "verification_readiness": summarize_verification_readiness(ledger),
        "graduation_criteria": dict(GRADUATION_CRITERIA),
    }
