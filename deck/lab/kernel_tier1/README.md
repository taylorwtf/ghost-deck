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
   compiler diagnostics for `BUILD_RC=2`, enforcing exit code `0`, running
   `make modules_install` into a staged directory, archiving `Module.symvers`
   with SHA-256, and verifying every `.ko` ELF `.modinfo` `vermagic` matches
   `3.18.140-lineageos-gf21bb40e154a` via `modinfo.py`.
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
6. **Verify live `.ko` lifecycle (Gate 3)** on-device (`module_lifecycle.py`),
   enforcing SHA-256 and `.modinfo` `vermagic` verification against `/proc/version`
   before kernel entry, supporting `--dry-run`, executing `insmod`/`rmmod`, and
   checking `/proc/modules` and `/sys/fs/pstore`.
7. **Roll back** in one command (`rollback_boot.sh`) with verified SHA-256
   checksums before touching `fastboot`.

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

## Tier-1 Kconfig Scope (`tier1.fragment`)

Enabled built-in (`=y`):
- `CONFIG_MODULES=y`, `CONFIG_MODULE_UNLOAD=y`, `CONFIG_MODVERSIONS=y`
- `CONFIG_FUNCTION_TRACER=y`, `CONFIG_FUNCTION_GRAPH_TRACER=y`,
  `CONFIG_FTRACE_SYSCALLS=y`, `CONFIG_STACK_TRACER=y`
- `CONFIG_NF_TABLES=y`, `CONFIG_NF_TABLES_IPV4=y`, `CONFIG_NF_TABLES_IPV6=y`,
  `CONFIG_NF_TABLES_INET=y`, and core `CONFIG_NFT_*` expressions
  (`META`, `CT`, `RBTREE`, `HASH`, `COUNTER`, `LOG`, `LIMIT`, `REJECT`)
- `CONFIG_VETH=y`
- `CONFIG_VXLAN=y`
- `CONFIG_USB_CONFIGFS=y` with `SERIAL`, `ACM`, `ECM`, and `MASS_STORAGE`
- `CONFIG_USB_SERIAL=y`

Enabled loadable in-tree modules (`=m`):
- USB serial (Lane A): `CONFIG_USB_SERIAL_FTDI_SIO=m`, `CONFIG_USB_SERIAL_CP210X=m`,
  `CONFIG_USB_SERIAL_PL2303=m`, `CONFIG_USB_SERIAL_CH341=m`, `CONFIG_USB_ACM=m`
- Modular RF (Lane C): `CONFIG_ATH9K_HTC=m`, `CONFIG_DVB_USB_RTL28XXU=m`

Explicitly rejected by `kconfig.py`:
- `CONFIG_KPROBES*` / `CONFIG_KPROBE_EVENTS` / `CONFIG_OPTPROBES`
- `CONFIG_BPF_SYSCALL`
- `CONFIG_IIO` / `CONFIG_IIO_*`
- `*SCHEDUTIL*` (`CONFIG_CPU_FREQ_GOV_SCHEDUTIL`)
- `CONFIG_USB_G_HID` / `CONFIG_USB_CONFIGFS_F_HID` / `CONFIG_USB_F_HID`

## Operator Workflow

### 1. Validate Kconfig Fragment (Host)
```sh
python3 deck/lab/kernel_tier1/kconfig.py --fragment deck/lab/kernel_tier1/tier1.fragment
```

### 2. Build on DEATHSTAR (Offline Local Checkout)
```sh
DECK_LAB_KERNEL_TIER1=1 sh deck/lab/kernel_tier1/build_tier1.sh \
  --kernel-src /root/legend/lukaspieper-msm8953 \
  --out-dir /root/tier1-out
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

### 5. Boot Test & On-Device Audit
Prefer non-destructive RAM boot if supported by the TB-X704V bootloader; otherwise
flash during a maintenance window with the verified rollback backup ready:
```sh
fastboot boot /root/tier1-out/tier1-boot.img
# On-device post-boot audit:
DECK_LAB_KERNEL_TIER1=1 python3 /root/deck/lab/kernel_tier1/audit_probe.py
```

### 6. Gate 3 Live `.ko` Module Lifecycle Verification (Dry-Run First)
```sh
# Dry-run verifies SHA-256 and ELF .modinfo vermagic without calling insmod/rmmod:
DECK_LAB_KERNEL_TIER1=1 python3 /root/deck/lab/kernel_tier1/module_lifecycle.py \
  --ko /data/local/lab/kernel_tier1/modules_stage/lib/modules/3.18.140-lineageos-gf21bb40e154a/kernel/drivers/usb/serial/ftdi_sio.ko \
  --manifest /data/local/lab/kernel_tier1/modules_stage/modules.sha256 \
  --dry-run

# Execute live insmod + /proc/modules + rmmod + /sys/fs/pstore verification:
DECK_LAB_KERNEL_TIER1=1 python3 /root/deck/lab/kernel_tier1/module_lifecycle.py \
  --ko /data/local/lab/kernel_tier1/modules_stage/lib/modules/3.18.140-lineageos-gf21bb40e154a/kernel/drivers/usb/serial/ftdi_sio.ko \
  --manifest /data/local/lab/kernel_tier1/modules_stage/modules.sha256
```

### 7. One-Command Rollback
```sh
# Emit verified restore command (default safe mode):
DECK_LAB_KERNEL_TIER1=1 sh deck/lab/kernel_tier1/rollback_boot.sh \
  --backup-dir /root/tier1-backup

# Execute verified fastboot flash boot:
DECK_LAB_KERNEL_TIER1=1 sh deck/lab/kernel_tier1/rollback_boot.sh \
  --backup-dir /root/tier1-backup --execute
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
