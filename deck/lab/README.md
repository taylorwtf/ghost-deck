# Ghost Deck Lab Spike: Untethered Qualcomm DIAG via Vendored `adb_bridge`

## Purpose

`deck/lte/lte_watch.py` opens `/dev/diag` and forwards raw TCP bytes without issuing
`DIAG_IOCTL_SWITCH_LOGGING` (`MEMORY_DEVICE_MODE`) or prepending the 4-byte
`USER_SPACE_DATA_TYPE` (`0x20`) header. On the TB-X704V (`MSM8953`), raw writes to
`/dev/diag` return `EIO`/`EINVAL`, and DIAG capture stops whenever the Windows USB
cable disconnects.

`deck/lab/standalone_diag_probe.py` is an isolated, opt-in R&D spike that stages and
runs the vendored ARM64 Android ELF binary
`deck/lte/qcsuper/src/qcsuper/inputs/adb_bridge/adb_bridge` (linked against
`/system/bin/linker64`) to validate untethered on-device DIAG capture without touching
production `lte_watch.py`, `rf_collector.py`, `deck_watchdog.sh`, `deck_supervisor.py`,
or `:8400`.

## Safety & Opt-In Guards

- **Opt-in required**: Must set `DECK_LAB_STANDALONE_DIAG=1`; otherwise exits cleanly
  with `STANDBY` and zero synthetic frames.
- **Exclusive lockfile**: Acquires a non-blocking `flock` on
  `/data/adb/edge-core/diag_lab.lock`; exits cleanly with `STANDBY` on contention.
- **Single-consumer guard**: Inspects `/proc` for active `lte_watch.py` or any open
  `/dev/diag` holder; exits cleanly with `STANDBY` if busy or missing.
- **50 MB ring cap**: Captures DLF and PCAP frames into `/root/deck/lab/ring/` and
  enforces a 50 MB oldest-first trim cap.
- **Exposure restriction & binary freshness gate**: `adb_bridge.c:L763` binds
  `127.0.0.1` (`INADDR_LOOPBACK`) on TCP port `43555`, and the committed ARM64 binary
  embeds the SHA-256 of `adb_bridge.c` alongside `adb_bridge.manifest.json`. Before
  launching `adb_bridge`, `standalone_diag_probe.py` verifies source-to-binary parity
  (failing closed with `STALE_ADB_BRIDGE` on mismatch) and installs a best-effort
  temporary `iptables` rule dropping non-loopback ingress on port `43555` (removed on
  exit or `SIGTERM`).

## Rebuilding `adb_bridge` (Portable Android NDK)

Whenever `deck/lte/qcsuper/src/qcsuper/inputs/adb_bridge/adb_bridge.c` is modified,
rebuild the vendored ARM64 PIE binary (linked against `/system/bin/linker64`) and
refresh `adb_bridge.manifest.json` on any Linux workstation with the Android NDK:

```sh
ANDROID_NDK_HOME=/path/to/android-ndk make -C deck/lte/qcsuper/src/qcsuper/inputs/adb_bridge
```

`ANDROID_NDK_ROOT` or an explicit `CC=/path/to/aarch64-linux-android21-clang` override
are also supported. Both `tests/test_lab_standalone_diag_probe.py` and
`standalone_diag_probe.py` fail closed if `adb_bridge.c` diverges from the committed
binary or manifest.

## Unverified Hardware Assumptions

Until an operator executes this probe on-device during a scheduled `lte_watch.py`
maintenance window with the USB cable physically unplugged, the following remain
**unverified hardware assumptions**:

1. Live `/dev/diag` mode switching (`DIAG_IOCTL_SWITCH_LOGGING` -> `MEMORY_DEVICE_MODE`,
   Android 7–11 struct size probing, and `libdiag.so` fallback) in the vendored ARM64
   `adb_bridge` binary on TB-X704V.
2. Read-only `efs_shell.py` inspection (`device_info`, `ls /`) over `127.0.0.1:43555`
   without USB tethering.

## On-Device Maintenance Window Run

```sh
# 1. Pause production lte_watch.py during a scheduled maintenance window
# 2. Physically unplug the USB cable from the Windows host
# 3. Run the opt-in probe (with optional --efs-probe for read-only EFS2 inspection)
DECK_LAB_STANDALONE_DIAG=1 python3 /root/deck/lab/standalone_diag_probe.py --capture-seconds 60
```

Real-signal verification requires:
- DMS `--info` handshake containing `MSM8953` and `MPSS` firmware strings.
- Non-zero `0xB0C0` LTE RRC OTA/MIB frames in captured `.dlf` files.
- Non-zero `0xB112` PHY RSSI frames (valid dBm range `-140..-20`) in captured `.dlf` files.

## Graduation Criteria

Do **not** modify production `deck/lte/lte_watch.py` or `deck/rf_collector.py` until
all of the following pass on-device:

1. 30 minutes of continuous untethered capture with zero `EIO`/`EINVAL` errors.
2. Total pipeline RSS remains under 350 MB.
3. `adb_bridge.c:L763` is patched and rebuilt to bind `127.0.0.1` (`INADDR_LOOPBACK`)
   instead of `INADDR_ANY`.
4. Cold-reboot soak test passes with automatic recovery.
