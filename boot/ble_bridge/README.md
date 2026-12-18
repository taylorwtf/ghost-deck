# Android 7.1.1 BLE Scanner Bridge (`ble_bridge`)

Host-side BLE advertisement scanner for the Lenovo TB-X704V (Android 7.1.1, API 25).

## Why this exists

Per `deck/STAGE2_REPORT.md`:
- Running `app_process` as Magisk `root` (`u:r:magisk:s0`) hits Android Binder SELinux denial when talking to `bluetooth_manager`.
- Stock Lenovo Android 7.1.1 `svc` lacks a `bluetooth` subcommand.

`BleScannerBridge` runs under the unprivileged Android `shell` domain (`uid 2000`, `u:r:shell:s0`) via `su 2000`, which is permitted to query `BluetoothAdapter` and run `BluetoothLeScanner.startScan()`. The root-owned `deck/ble_poll.sh` daemon supervises invocations, validates JSON output, and atomically writes snapshots into `/data/adb/edge-core/ble_state.json` (`root:root`, `0600`) for `deck/rf_collector.py` inside the Ubuntu chroot.

## Build

```sh
export ANDROID_SDK_ROOT=/path/to/android-sdk
sh boot/ble_bridge/build_dex.sh
```

This produces `boot/ble_bridge/ble_bridge.dex`.

## Deploy to device

```sh
adb push boot/ble_bridge/ble_bridge.dex /data/local/tmp/ble_bridge.dex
adb shell "su -c '
  mkdir -p /data/adb/edge-core &&
  chown 0:0 /data/adb/edge-core &&
  chmod 755 /data/adb/edge-core &&
  mv /data/local/tmp/ble_bridge.dex /data/adb/edge-core/ble_bridge.dex &&
  chown 0:0 /data/adb/edge-core/ble_bridge.dex &&
  chmod 644 /data/adb/edge-core/ble_bridge.dex
'"
```

Deploy `deck/ble_poll.sh` inside the chroot at `/root/deck/ble_poll.sh` with `chown 0:0` and `chmod 0700`. `deck/deck_watchdog.sh` automatically launches and supervises it within 20 seconds.

## Zero-mock contract

When Bluetooth is turned off in Android Settings (or unavailable), `BleScannerBridge` outputs:
```json
{"ts": ..., "status": "STANDBY_STACK_LOCKED", "adapter_enabled": false, "scan_ms": 4000, "source": "android_ble_bridge", "reason": "adapter_disabled", "devices": []}
```
`rf_collector.py` reverts `ble` to `STANDBY_STACK_LOCKED` and `rf_watchdog.py` silences BLE tracker alerts until live scans resume.
