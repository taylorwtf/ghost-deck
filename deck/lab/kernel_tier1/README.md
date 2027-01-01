# Ghost Deck Lab Spike: TB-X704V Tier-1 Kernel Swap, DTB Verifier & Rollback Harness

## Purpose

The Lenovo Tab 4 10 Plus (`TB-X704V`, `MSM8953`) runs kernel
`3.18.140-lineageos-gf21bb40e154a` (built from `lukaspieper/msm8953` commit
`f21bb40e154a`, `lineageos_tbx704_defconfig`) with six zero-risk Kconfig features
compiled out — including `CONFIG_MODULES`.

`deck/lab/kernel_tier1/` provides an isolated, opt-in (`DECK_LAB_KERNEL_TIER1=1`)
end-to-end harness to:

1. **Validate** a declarative Tier-1 Kconfig fragment (`tier1.fragment`) via
   `kconfig.py`, enforcing all six zero-risk flags and explicitly rejecting
   out-of-scope flags (`KPROBES`, bare `BPF_SYSCALL`, `IIO`, `schedutil`,
   orphaned `f_hid`).
2. **Build** `Image.gz-dtb` and in-tree `.ko` modules on DEATHSTAR via
   `build_tier1.sh` pinned to `lukaspieper/msm8953@f21bb40e154a`, capturing full
   compiler diagnostics for `BUILD_RC=2` and enforcing exit code `0`.
3. **Verify** `tbx704-msm8953-qrd.dtb` matches the exact `252,059`-byte FDT
   `totalsize` measured at offset `10,929,399` in the live `boot.img` via
   `dtb_verify.py`.
4. **Swap** only the kernel payload (`Image.gz-dtb`) inside an offline
   `magiskboot` workflow (`swap_boot_kernel.sh`), archiving the stock `boot.img`
   with a SHA-256 manifest while keeping Magisk v27 and `overlay.d` ADB keys
   (`boot/patch-boot-adb-keys.sh:L188-L216`) byte-identical in `ramdisk.cpio`.
5. **Audit** post-boot kernel state on-device (`audit_probe.py`) using
   `deck/lab/runtime.py` (`LabInstanceLock`, `RotatingJsonlWriter`) to inspect
   `/proc/config.gz`, `/proc/modules`, `/proc/version` (`vermagic` parity), and
   `/sys/fs/pstore`.
6. **Roll back** in one command (`rollback_boot.sh`) with verified SHA-256
   checksums before touching `fastboot`.
7. **Probe zero-rebuild `con_mode=4` monitor mode** (`prima_monitor_probe.py`)
   on the stock `prima` 3.18.140 driver over a verified USB ADB session, with
   bounded radiotap capture and guaranteed `con_mode=0` restoration.

## Safety & Guardrails

- **Production isolation**: All artifacts live under `deck/lab/kernel_tier1/`
  and runtime output defaults to `/data/local/lab/kernel_tier1/`. Production
  guards (`boot/patch-boot-adb-keys.sh`, `boot/bcb_hygiene.sh`,
  `boot/10-a506-zap-pil.sh`, `boot/99-deck.sh`, `deck_watchdog.sh`, `/dev/diag`,
  `:8400`, `rf_collector.py`, `amap_es56.js`, `index.html`) are untouched.
- **Explicit opt-in**: Every build, swap, rollback, and on-device audit command
  requires `DECK_LAB_KERNEL_TIER1=1`; otherwise it exits cleanly with `STANDBY`.
- **ZERO-MOCK**: Emits explicit `STANDBY` when `/proc/config.gz`, `/proc/modules`,
  `magiskboot`, `fastboot`, or local kernel checkouts are absent. Never
  synthesizes Kconfig flags, DTB sizes, or module lists.
- **OFFLINE-FIRST**: Python 3 standard library + POSIX shell only; zero external
  network calls.
- **SELF-HEALING**: Refuses symlinked paths and fails closed on DTB size
  mismatch, non-zero `BUILD_RC`, missing `overlay.d`/Magisk ramdisk entries, or
  missing/corrupt stock `boot.img` backup before touching `fastboot`.

## Tier-1 Kconfig Scope (`tier1.fragment` + `profiles/*.fragment`)

Base built-in profile (`tier1.fragment`, `=y` only):
- `CONFIG_MODULES=y`, `CONFIG_MODULE_UNLOAD=y`, `CONFIG_MODVERSIONS=y`
- `CONFIG_FUNCTION_TRACER=y`, `CONFIG_FUNCTION_GRAPH_TRACER=y`,
  `CONFIG_FTRACE_SYSCALLS=y`, `CONFIG_STACK_TRACER=y`
- `CONFIG_NF_TABLES=y` + `CONFIG_NF_TABLES_{INET,IPV4,IPV6}=y` + core `CONFIG_NFT_*=y`
- `CONFIG_VETH=y`
- `CONFIG_VXLAN=y`
- `CONFIG_USB_CONFIGFS=y` + non-forbidden `CONFIG_USB_CONFIGFS_*=y`

Composable modular driver profiles (`profiles/*.fragment`, `=m`):
- `profiles/usb-serial.fragment`: `ftdi_sio`, `cp210x`, `pl2303`, `ch341`, `cdc_acm`
- `profiles/rf-dongles.fragment`: `ATH9K_HTC`, `RTL28XXU`

Explicitly rejected by `kconfig.py`:
- `CONFIG_KPROBES*` / `CONFIG_KPROBE_EVENTS` / `CONFIG_OPTPROBES`
- `CONFIG_BPF_SYSCALL`
- `CONFIG_IIO` / `CONFIG_IIO_*`
- `*SCHEDUTIL*` (`CONFIG_CPU_FREQ_GOV_SCHEDUTIL`)
- `CONFIG_USB_G_HID` / `CONFIG_USB_CONFIGFS_F_HID` / `CONFIG_USB_F_HID`

## Operator Workflow

### 1. Validate Kconfig Fragment + Modular Profile (Host)
```sh
python3 deck/lab/kernel_tier1/kconfig.py \
  --fragment deck/lab/kernel_tier1/tier1.fragment \
  --profile deck/lab/kernel_tier1/profiles/usb-serial.fragment
```

### 2. Build on DEATHSTAR (Offline Local Checkout)
```sh
# Minimal Gate 1 build with low-risk USB serial modules:
DECK_LAB_KERNEL_TIER1=1 sh deck/lab/kernel_tier1/build_tier1.sh \
  --kernel-src /root/legend/lukaspieper-msm8953 \
  --out-dir /root/tier1-out \
  --module-profile usb-serial

# Optional RF dongle modules (independently composable):
DECK_LAB_KERNEL_TIER1=1 sh deck/lab/kernel_tier1/build_tier1.sh \
  --kernel-src /root/legend/lukaspieper-msm8953 \
  --out-dir /root/tier1-out-rf \
  --module-profile usb-serial \
  --module-profile rf-dongles
```

### 3. Verify `Image.gz-dtb` and `tbx704-msm8953-qrd.dtb`
```sh
python3 deck/lab/kernel_tier1/dtb_verify.py \
  --image /root/tier1-out/build/arch/arm64/boot/Image.gz-dtb \
  --dtb /root/tier1-out/build/arch/arm64/boot/dts/qcom/tbx704-msm8953-qrd.dtb
```

### 4. Offline `magiskboot` Kernel Swap (Dry-Run First)
```sh
DECK_LAB_KERNEL_TIER1=1 sh deck/lab/kernel_tier1/swap_boot_kernel.sh \
  --boot /path/to/magisk-adb-boot.img \
  --kernel /root/tier1-out/build/arch/arm64/boot/Image.gz-dtb \
  --backup-dir /root/tier1-backup \
  --dry-run

DECK_LAB_KERNEL_TIER1=1 sh deck/lab/kernel_tier1/swap_boot_kernel.sh \
  --boot /path/to/magisk-adb-boot.img \
  --kernel /root/tier1-out/build/arch/arm64/boot/Image.gz-dtb \
  --backup-dir /root/tier1-backup \
  --out /root/tier1-out/tier1-boot.img
```

### 5. Boot Test, On-Device Audit & Gate 3 `.ko` Probe
Prefer non-destructive RAM boot if supported by the TB-X704V bootloader; otherwise
flash during a maintenance window with the verified rollback backup ready:
```sh
fastboot boot /root/tier1-out/tier1-boot.img
# On-device post-boot audit (Gate 2):
DECK_LAB_KERNEL_TIER1=1 python3 /root/deck/lab/kernel_tier1/audit_probe.py

# Gate 3 single-.ko vermagic preflight (dry-run default):
DECK_LAB_KERNEL_TIER1=1 sh /root/deck/lab/kernel_tier1/gate3_module_probe.sh \
  --ko /data/local/tmp/ftdi_sio.ko

# Gate 3 live insmod/rmmod cycle:
DECK_LAB_KERNEL_TIER1=1 sh /root/deck/lab/kernel_tier1/gate3_module_probe.sh \
  --ko /data/local/tmp/ftdi_sio.ko --execute
```

### 6. One-Command Rollback
```sh
# Emit verified restore command (default safe mode):
DECK_LAB_KERNEL_TIER1=1 sh deck/lab/kernel_tier1/rollback_boot.sh \
  --backup-dir /root/tier1-backup

# Execute verified fastboot flash boot:
DECK_LAB_KERNEL_TIER1=1 sh deck/lab/kernel_tier1/rollback_boot.sh \
  --backup-dir /root/tier1-backup --execute
```

### 7. Zero-Rebuild `prima` Monitor-Mode Probe (`con_mode=4`)
Tests whether the stock TB-X704V `prima` 3.18.140 driver accepts `con_mode=4`
via `/sys/module/wlan/parameters/con_mode` without rebuilding or flashing the
kernel.

**USB ADB prerequisites:**
- Switching `prima` into `con_mode=4` drops LAN Wi-Fi immediately. Always run
  this probe from a **USB ADB shell** (`adb shell`), **never** over Wi-Fi SSH
  or wireless TCP ADB (`<ip>:5555`).
- The probe refuses `--execute` if `SSH_CONNECTION`, `SSH_CLIENT`, or `SSH_TTY`
  is set, or if USB ADB cannot be verified via
  `/sys/class/android_usb/android0/state` (`CONFIGURED` with `adb`) or
  `adb devices -l` (`usb:` transport).
- Without `--execute`, the probe runs read-only preflight checks and exits
  cleanly with `STANDBY`.
- With `--execute`, the capture window defaults to `5` seconds (capped at `30`
  seconds), and a `try/finally` block plus `SIGINT`/`SIGTERM` handlers always
  restore `con_mode=0`, bring `wlan0` back up, and verify `con_mode` reads `0`.

```sh
# Read-only preflight (dry-run, exits STANDBY):
DECK_LAB_KERNEL_TIER1=1 python3 deck/lab/kernel_tier1/prima_monitor_probe.py

# Live bounded monitor-mode probe over verified USB ADB (5s default, max 30s):
DECK_LAB_KERNEL_TIER1=1 python3 deck/lab/kernel_tier1/prima_monitor_probe.py \
  --execute --duration-s 5
```

## Unverified Hardware Assumptions

The following items require live verification on DEATHSTAR and physical TB-X704V
hardware before graduation:

1. Root cause of `BUILD_RC=2` on DEATHSTAR under `gcc-14` when assembling `Image.gz-dtb`.
2. Whether the TB-X704V bootloader supports non-destructive `fastboot boot` RAM
   loading or requires `fastboot flash boot`.
3. Visibility of `/proc/config.gz` and `/proc/modules` from inside the Ubuntu 22.04
   chroot versus the Android root shell.
4. Runtime `insmod` and `rmmod` stability of `prima` Wi-Fi and USB serial `.ko`
   modules (`ftdi_sio`, `cp210x`, `pl2303`, `cdc_acm`) under `CONFIG_MODVERSIONS=y`.
5. Whether the stock TB-X704V WCN3660B/`prima` 3.18.140 firmware accepts
   `con_mode=4` and emits 802.11 radiotap frames without kernel rebuild.
