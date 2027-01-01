This directory contains a C program cross-compiled to 64-bit ARM (`aarch64` PIE, linked against `/system/bin/linker64`), intended to be staged on the Android device to expose a loopback TCP service (`127.0.0.1:43555`) bridging `/dev/diag` and QCSuper.

For more information on what is the `/dev/diag` device, please read [The Diag protocol.md](../../../docs/The%20Diag%20protocol.md).

For looking at the Python source code performing the upload process to the Android device, you can look at [`inputs/adb.py`](../adb.py).

## Rebuilding with the Android NDK

1. Download and extract the pre-built [Android NDK toolchain](https://developer.android.com/ndk/downloads/) (e.g. NDK r28b).
2. Run `make` with `ANDROID_NDK_HOME` (or `ANDROID_NDK_ROOT`) pointing to the extracted NDK directory:

```sh
ANDROID_NDK_HOME=/path/to/android-ndk make
```

You can also pass an explicit compiler override:

```sh
make CC=/path/to/android-ndk/toolchains/llvm/prebuilt/linux-x86_64/bin/aarch64-linux-android21-clang
```

The `Makefile` computes the SHA-256 digest of `adb_bridge.c` and its helper sources (`adb_bridge_clients.{c,h}`, `adb_bridge_diag.{c,h}`), embeds `ADB_BRIDGE_SOURCE_SHA256=<digest>` into the `adb_bridge` binary, and writes `adb_bridge.manifest.json` with `source_sha256`, `helper_sources`, and `binary_sha256`. Commit both `adb_bridge` and `adb_bridge.manifest.json` whenever any C source or header changes so runtime and unit test freshness gates pass.

## Running Host C Unit Tests

Pure client-table management (`adb_bridge_clients.c`) and DIAG framing/write helpers (`adb_bridge_diag.c`) can be tested on any Linux host without installing the Android NDK:

```sh
make test
```

You can override the host compiler via `HOST_CC=clang make test`.
