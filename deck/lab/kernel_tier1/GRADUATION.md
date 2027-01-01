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
- Run `DECK_LAB_KERNEL_TIER1=1 python3 /root/deck/lab/kernel_tier1/audit_probe.py`.
- **Pass criteria:**
  - `audit_probe.py` reports `status == "PASS"`:
    - All six Tier-1 Kconfig feature groups are `=y` in `/proc/config.gz` with
      zero forbidden non-Tier-1 flags.
    - `/proc/modules` is readable.
    - `/proc/version` matches `vermagic` (`3.18.140-lineageos-gf21bb40e154a`).
    - `/sys/fs/pstore` has zero new `console-ramoops*` / `dmesg-ramoops*` files.
  - `a506_zap` GPU PIL status remains `OK_HEALTHY` (`boot/10-a506-zap-pil.sh:L711-L715`).
  - `misc` BCB remains clean (`boot/bcb_hygiene.sh:L615-L620`).
  - `deck_watchdog.sh`, `/dev/diag`, and `:8400` remain healthy.

---

## Gate 3 — 3x Cold-Reboot Soak & Live `.ko` Load/Unload
- **Pass criteria:**
  - The Tier-1 kernel survives **3 consecutive cold reboots** with zero
    `/sys/fs/pstore` ramoops panics and healthy `deck_watchdog.sh`, `/dev/diag`,
    and `:8400`.
  - At least one in-tree `.ko` module (e.g., USB serial `ftdi_sio`/`cp210x`/`pl2303`/`cdc_acm`
    or `prima` Wi-Fi) loads via `insmod` and unloads cleanly via `rmmod` with
    matching `vermagic` under `CONFIG_MODVERSIONS=y`.
  - **Stage 1 (`con_mode=4` stock probe):** Over verified USB ADB,
    `DECK_LAB_KERNEL_TIER1=1 python3 deck/lab/kernel_tier1/prima_monitor_probe.py --execute --duration-s 5`
    records measured radiotap frame counts (or explicitly documents stock
    firmware refusal) and restores `con_mode=0` with `wifi_recovered == true`.
  - **Stage 2 (`prima` `.ko` iteration, if Stage 1 yields 0 frames or hangs):**
    - `DECK_LAB_KERNEL_TIER1=1 sh deck/lab/kernel_tier1/build_prima_ko.sh --kernel-src <dir> --build-dir <tier1-out/build> [--patch <file>]`
      exits `0` with `vermagic` matching `3.18.140-lineageos-gf21bb40e154a`,
      `modversions_verified == true`, and `mod_unload_verified == true`.
    - `DECK_LAB_KERNEL_TIER1=1 python3 deck/lab/kernel_tier1/prima_monitor_probe.py --execute --module-ko <wlan.ko> --stock-module-ko <stock-wlan.ko> --duration-s 5`
      swaps in the candidate module with zero `dmesg` oops, captures radiotap
      frames, and cleanly rolls back to stock `wlan.ko` with `con_mode=0` and
      `rollback_ok == true`.

---

## Gate 4 — End-to-End Physical Rollback Verification
- Run `DECK_LAB_KERNEL_TIER1=1 sh deck/lab/kernel_tier1/rollback_boot.sh --backup-dir <dir> --execute`.
- **Pass criteria:**
  - Archived `stock_boot.img` passes SHA-256 verification before `fastboot flash boot`.
  - Tablet boots cleanly back to the stock `3.18.140-lineageos-gf21bb40e154a` kernel
    with zero `/sys/fs/pstore` crash artifacts.
