This directory contains compiled binaries of certain tools which are used when the user lacks these on their machine; namely, `adb`.

Putting compiled binaries here is meant to ease the installation process.

Using `./update_tools.sh` will update `adb` to the latest version.

> **Ghost Deck note:** Prebuilt host `adb` binaries (`adb/adb_linux`, `adb/adb_macos`, `adb/adb_windows.exe`, `adb/AdbWinApi.dll`, `adb/AdbWinUsbApi.dll`, and `adb/lib64/libc++.dylib`) are intentionally omitted on Ghost Deck. The target device runs an Ubuntu 22.04 arm64 chroot and `deck/lte/lte_watch.py` launches `qcsuper.py --tcp 127.0.0.1:9999` rather than `--adb`. Do not run `./update_tools.sh` or re-commit host ADB binaries into `deck/`. If `--adb` is ever invoked manually on a host machine, `AdbConnector` uses `adb` from `PATH` or an explicit `adb_exe` override.
