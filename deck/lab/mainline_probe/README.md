# Ghost Deck Lab: Isolated `lk2nd` RAM-Boot Probe, TB-X704V DTS Draft & LTE Parity Gate

## Purpose

The downstream `3.18.140-lineageos-gf21bb40e154a` kernel on the Lenovo Tab 4 10 Plus (`TB-X704V`, Qualcomm `MSM8953`) blocks modern eBPF, arm64 kprobes, `schedutil`, mainline `wcn36xx` monitor mode, and Rust `musl std` agents. Upstream `msm8953-mainline/linux` (`7.3.0`, branch `barni2000/7.3/develop`) carries sibling `msm8953-lenovo-kuntao.dts`, and `msm8916-mainline/lk2nd` release `23.1` ships prebuilt `lk2nd-msm8953.img`.

This package (`deck/lab/mainline_probe/`) establishes a strictly isolated, non-destructive, offline-first feasibility probe before committing to any persistent bootloader changes or `drivers/char/diag` backports.

## Safety & Isolation Guardrails

- **Opt-in required**: Set `DECK_LAB_MAINLINE_PROBE=1`. Running without it exits cleanly (`rc=0`) with `STANDBY` (`STANDBY_OPT_IN_REQUIRED`) and zero filesystem or subprocess side effects.
- **Production isolation**: All artifacts live inside `deck/lab/mainline_probe/`. Never modifies `boot/10-a506-zap-pil.sh`, `boot/patch-boot-adb-keys.sh`, `deck/deck_watchdog.sh`, `deck/rf_collector.py`, `deck/amap_es56.js`, `deck/index.html`, `/dev/diag` consumers, or `:8400` listeners.
- **Zero flash writes**: `ram_boot.py` only permits volatile-RAM `fastboot boot <image>` and rejects `fastboot flash`, `fastboot erase`, `fastboot format`, `fastboot oem`, `fastboot flashing`, and any `boot`/`recovery`/`modem`/`misc` partition write arguments.
- **Offline SHA-256 verification**: Requires a verified 64-hex SHA-256 digest (`--expected-sha256` or `--sha256-manifest`) before invoking `fastboot boot`.
- **ZERO-MOCK**: Never fabricates `dmesg`, DRM connector states, `wcn36xx` interfaces, or QMI/DIAG frames. Reports explicit `STANDBY` reason codes when tools, devices, images, or live observations are absent.
- **SELF-HEALING**: Reuses `LabInstanceLock`, `RotatingJsonlWriter`, and `lab_runtime_dir` from `deck/lab/runtime.py`. Runtime state resolves in strict precedence order: explicit `--runtime-dir`, `$DECK_LAB_RUNTIME_ROOT/mainline_probe/`, on-device `/data/local/lab/mainline_probe/` (when `/data/local/lab` or `/data/local` exists and is writable), and automatic host fallback under `<tempdir>/ghost_deck_lab/mainline_probe/`. Explicit unwritable paths report structured `STANDBY_LOCK_IO_ERROR` JSON (`rc=0`) rather than silently falling back. A cold reboot restores LineageOS 18.1, `deck_watchdog.sh`, `/dev/diag`, and `:8400` automatically with zero manual recovery steps.
- **No proprietary blobs in Git**: Never commit `a506_zap` firmware binaries, prebuilt `lk2nd-msm8953.img`, or compiled kernel images.

## Package Contents

- `msm8953-lenovo-tb-x704v.dts`: Text-only mainline DTS draft derived from `msm8953-lenovo-kuntao.dts`, wiring verified `a506_zap` PIL firmware (`boot/10-a506-zap-pil.sh:L1-L27`) and `goodix-ts` (`deck/talk_ptt.py:L4-L28`), with explicit `UNVERIFIED:` markers on board GPIOs, regulators, `NT51021B` panel, and `wcn36xx`.
- `nt51021b_panel_manifest.json`: Text-only `NT51021B` manifest compatible with `linux-mdss-dsi-panel-driver-generator`, with empty ZERO-MOCK init command placeholders and live downstream DTB extraction steps.
- `artifacts.py`: Offline Python 3 stdlib syntax and schema validators for the DTS draft and panel manifest.
- `ram_boot.py`: Non-destructive `fastboot boot` harness with forbidden-command rejection and offline SHA-256 verification.
- `lte_parity_gate.py`: Mainline QMI vs `/dev/diag` (`0xB0C0` LTE RRC OTA, `0xB112` PHY RSSI) telemetry parity gate, MSM8953 RPMSG IPCRTR / remoteproc / `AF_QIPCRTR` endpoint scanner, and live collector orchestration.
- `qrtr_qmi.py`: Pure-Python stdlib `AF_QIPCRTR` (address family `42`) client for QRTR service lookup and QMI-NAS (`0x03`) serving-cell TLV decoding (`0x0024`, `0x0043`, `0x004F`).
- `diag_hdlc.py`: Bounded pure-Python stdlib `/dev/diag` HDLC frame reader and log-mask configurator counting real `0xB0C0` and `0xB112` log packets without QCSuper.
- `feasibility_matrix.py`: Structured hardware feasibility matrix, 4-point real-signal verification plan, and graduation criteria.
- `probe.py` / `__main__.py`: Opt-in CLI orchestrator (`status`, `validate`, `ram-boot`, `verify-mainline`, `parity`, `matrix`).

## Usage

On Linux hosts where `/data/local` is unavailable, opted-in runs automatically fall back to `<tempdir>/ghost_deck_lab/mainline_probe/` (while TB-X704V keeps `/data/local/lab/mainline_probe/`). To pin state to a specific path, pass `--runtime-dir <path>` (highest precedence) or set `DECK_LAB_RUNTIME_ROOT=<root>`.

```sh
# Without opt-in -> STANDBY with zero side effects
python3 -m deck.lab.mainline_probe

# Offline validation of TB-X704V DTS draft and NT51021B manifest
DECK_LAB_MAINLINE_PROBE=1 python3 -m deck.lab.mainline_probe validate

# Override runtime state directory explicitly (works before or after subcommand)
DECK_LAB_MAINLINE_PROBE=1 python3 -m deck.lab.mainline_probe status \
  --runtime-dir /tmp/my_mainline_probe

# Dry-run RAM-boot verification (offline SHA-256 + command guard check)
DECK_LAB_MAINLINE_PROBE=1 python3 -m deck.lab.mainline_probe ram-boot \
  --image /path/to/lk2nd-msm8953.img \
  --expected-sha256 <64-hex-sha256> \
  --dry-run

# Live host-assisted RAM boot during maintenance window (zero flash writes)
DECK_LAB_MAINLINE_PROBE=1 python3 -m deck.lab.mainline_probe ram-boot \
  --image /path/to/lk2nd-msm8953.img \
  --sha256-manifest /path/to/lk2nd-msm8953.sha256

# Dry-run two-stage verification pipeline (validates both images + commands offline)
DECK_LAB_MAINLINE_PROBE=1 python3 -m deck.lab.mainline_probe verify-mainline \
  --lk2nd-image /path/to/lk2nd-msm8953.img \
  --lk2nd-sha256 <64-hex-sha256> \
  --kernel-image /path/to/linux-7.3.0-boot.img \
  --kernel-sha256 <64-hex-sha256> \
  --serial <device-serial> \
  --dry-run

# Live two-stage verification pipeline (Steps 1-3 -> single JSON verification bundle)
DECK_LAB_MAINLINE_PROBE=1 python3 -m deck.lab.mainline_probe verify-mainline \
  --lk2nd-image /path/to/lk2nd-msm8953.img \
  --kernel-image /path/to/linux-7.3.0-boot.img \
  --sha256-manifest /path/to/images.sha256 \
  --serial <device-serial> \
  --bundle-out /tmp/tb_x704v_verification_bundle.json

# LTE parity gate evaluation against captured mainline QMI observation
DECK_LAB_MAINLINE_PROBE=1 python3 -m deck.lab.mainline_probe parity \
  --qmi-observation /path/to/mainline_qmi_capture.json

# Print structured hardware feasibility matrix
DECK_LAB_MAINLINE_PROBE=1 python3 -m deck.lab.mainline_probe matrix
```

## Hardware Feasibility Matrix

### Verified Facts (Repository Evidence)

| Fact | Subsystem | Evidence |
|---|---|---|
| Adreno 506 `a506_zap` PIL segments (`a506_zap.mdt`, `.b00`, `.b01`, `.b02`) live in `/firmware/image` | GPU PIL | `boot/10-a506-zap-pil.sh:L1-L27`, `docs/reconstruction.md:L226-L275` |
| Touchscreen binds `goodix-ts` on `/dev/input/event1` (`ABS_MT_TRACKING_ID` `0x39`) | Touch | `deck/talk_ptt.py:L4-L28` |
| Stock `fastboot` works; current repo tooling targets only Magisk `3.18.140` `boot.img` | Bootloader | `boot/patch-boot-adb-keys.sh:L166-L220`, `docs/reconstruction.md:L21-L58` |
| Ghost Deck LTE broadcast decode requires `/dev/diag` (`0xB0C0` RRC OTA, `0xB112` PHY RSSI) | LTE | `deck/lab/README.md:L5-L68`, `deck/STAGE2_REPORT.md:L39-L70` |

### Unverified On-Device Capabilities

- **`lk2nd` RAM execution**: Whether stock `aboot` executes `lk2nd-msm8953.img` (`23.1`) from volatile RAM via `fastboot boot`.
- **`NT51021B` DRM init**: Exact porch timings, pixel clock, MIPI DSI init commands, reset/backlight GPIOs, and `msm` DRM panel probe.
- **`wcn36xx` enumeration**: Mainline Wi-Fi/BT probe and monitor mode under Linux `7.3.0`.
- **QMI vs `/dev/diag` parity**: Whether mainline QMI exposes required cell identity, band, and signal strength fields or whether `drivers/char/diag` must be backported for `0xB0C0` / `0xB112`.
- **Board GPIOs & PMIC regulators**: Exact `pm8953`/`pmi8950` rails and TLMM GPIOs vs `msm8953-lenovo-kuntao.dts`.

## Real-Signal Verification Plan

All four on-device captures are required during a maintenance window:

1. **`lk2nd` banner**: Capture `lk2nd` USB fastboot or serial banner after `fastboot boot lk2nd-msm8953.img` with zero flash writes.
2. **Linux `7.3.0` boot logs**: Capture `uname -r` and `dmesg` showing `pm8953`, `goodix`, `msm` DRM panel probe, and `wcn36xx` status.
3. **Cold-reboot rollback**: Cold reboot the tablet and verify automatic return to LineageOS 18.1 with `deck_watchdog.sh`, `/dev/diag`, and `:8400` healthy.
4. **LTE parity report**: Run `lte_parity_gate.py` comparing live mainline QMI fields against `0xB0C0` and `0xB112` `/dev/diag` telemetry.

## Graduation Criteria

Do **not** modify `deck/rf_collector.py`, `deck/amap_es56.js`, `deck/index.html`, or production `boot/` scripts until all four real-signal checks pass on-device and the operator explicitly signs off on either QMI-only LTE telemetry or a follow-up `drivers/char/diag` backport.
