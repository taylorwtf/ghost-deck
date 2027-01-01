# Tier-1 Kernel Swap Lab Spike — Graduation Gates & Promotion Plan

Do **not** promote kernel-swap flags into `boot/patch-boot-adb-keys.sh` or
`docs/reconstruction.md`, and do **not** wire `.ko` module loading into
`deck/rf_collector.py`, `deck/lab/gnss_probe/probe.py`, or `deck/lab/rtl_sdr/`,
until all physical-hardware gates below pass with recorded artifacts.

---

## Gate 1 — DEATHSTAR Build & Exact DTB Byte-Match
- Run `DECK_LAB_KERNEL_TIER1=1 sh deck/lab/kernel_tier1/build_tier1.sh` against
  a local pinned checkout of `lukaspieper/msm8953` at commit `f21bb40e154a` with
  `lineageos_tbx704_defconfig`.
- **Pass criteria:**
  - `BUILD_RC == 0` with full diagnostics archived in `logs/build.log`.
  - `dtb_verify.py` confirms `tbx704-msm8953-qrd.dtb` is exactly `252,059` bytes
    inside `Image.gz-dtb` (`remaining_bytes == 252059`) and matches standalone DTB
    byte-for-byte.
  - `build_manifest.json` records `status == "PASS"` and non-empty `.ko` list.

---

## Gate 2 — Post-Boot Audit & Production Guard Integrity
- Boot the repacked image on TB-X704V (via `fastboot boot` if supported,
  otherwise during a maintenance window with verified `stock_boot.img` backup).
- Default production boots (`DECK_MOUNT_TIER1_FS=0`) mount full `sysfs` and
  read-only `/sys/fs/pstore` into the chroot while keeping `debugfs`,
  `tracefs`, `configfs`, and `/lib/modules` unmounted.
- During a Tier-1 graduation window, enable opt-in chroot lab mounts by setting
  `DECK_MOUNT_TIER1_FS=1` before running `boot/99-deck.sh` (or `prep()`), then
  run the host-side Gate 2 wrapper from the Android root shell:
  ```sh
  DECK_LAB_KERNEL_TIER1=1 sh deck/lab/kernel_tier1/gate2_host_audit.sh
  ```
- **Pass criteria:**
  - `gate2_host_audit.sh` exits `0` and emits `"status":"PASS"` only when both
    stages pass:
    - **Stage 1 (Android host guards):**
      - `a506_zap` GPU PIL status in `/data/adb/a506_zap/pil_status` remains
        `OK_HEALTHY` (`boot/10-a506-zap-pil.sh`).
      - `misc` BCB 32-byte command field remains all-zero / clean
        (`boot/bcb_hygiene.sh` read-only rules).
      - Host `/sys/fs/pstore` is actively mounted as `pstore` with zero
        `console-ramoops*` / `dmesg-ramoops*` crash files.
    - **Stage 2 (Chroot `audit_probe.py`):**
      - `DECK_LAB_KERNEL_TIER1=1 python3 /root/deck/lab/kernel_tier1/audit_probe.py`
        exits `0` and reports `status == "PASS"`:
        - All six Tier-1 Kconfig feature groups are `=y` in `/proc/config.gz`
          with zero forbidden non-Tier-1 flags (stock kernels fail closed with
          `STATE_FAIL` and exit `1`).
        - `/proc/modules` is readable.
        - `/proc/version` matches `vermagic` (`3.18.140-lineageos-gf21bb40e154a`).
        - `/sys/fs/pstore` is actively mounted as `pstore` in `/proc/mounts`
          (unmounted `pstore` fails closed with `PSTORE_NOT_MOUNTED` and exit `1`)
          with zero `console-ramoops*` / `dmesg-ramoops*` files.
        - Live Tier-1 interfaces are available: ftrace tracing directory,
          `configfs`, `nf_tables`, and `/lib/modules`.
        - Chroot-local production guards remain healthy: `deck_watchdog.sh` /
          `deck_supervisor.py`, `/dev/diag`, and `:8400`.
  - Note: Running `audit_probe.py` alone inside the chroot does not inspect
    host-only `/data/adb/a506_zap/pil_status` or raw `misc` BCB unless those
    paths are explicitly supplied via `--pil-status-file` / `--misc-device`.

---

## Gate 3 — 3x Cold-Reboot Soak & Live `.ko` Load/Unload
- **Pass criteria:**
  - The Tier-1 kernel survives **3 consecutive cold reboots** with zero
    `/sys/fs/pstore` ramoops panics and healthy `deck_watchdog.sh`, `/dev/diag`,
    and `:8400`.
  - At least one in-tree `.ko` module (e.g., USB serial `ftdi_sio`/`cp210x`/`pl2303`/`cdc_acm`
    or `prima` Wi-Fi) loads via `insmod` and unloads cleanly via `rmmod` with
    matching `vermagic` under `CONFIG_MODVERSIONS=y`.

---

## Gate 4 — End-to-End Physical Rollback Verification
- Run `DECK_LAB_KERNEL_TIER1=1 sh deck/lab/kernel_tier1/rollback_boot.sh --backup-dir <dir> --execute`.
- **Pass criteria:**
  - Archived `stock_boot.img` passes SHA-256 verification before `fastboot flash boot`.
  - Tablet boots cleanly back to the stock `3.18.140-lineageos-gf21bb40e154a` kernel
    with zero `/sys/fs/pstore` crash artifacts.
