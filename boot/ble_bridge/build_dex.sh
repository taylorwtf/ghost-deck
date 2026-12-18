#!/bin/sh
# Build ble_bridge.dex from BleScannerBridge.java against Android API 25 (Android 7.1.1).
# Requires ANDROID_SDK_ROOT (or ANDROID_HOME) with platforms/android-25/android.jar and build-tools.
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
SDK_ROOT="${ANDROID_SDK_ROOT:-${ANDROID_HOME:-}}"
API_LEVEL="${ANDROID_API_LEVEL:-25}"
OUT_DEX="${1:-$SCRIPT_DIR/ble_bridge.dex}"

if [ -z "$SDK_ROOT" ]; then
  printf 'ERROR: set ANDROID_SDK_ROOT or ANDROID_HOME to build ble_bridge.dex\n' >&2
  exit 1
fi

ANDROID_JAR="$SDK_ROOT/platforms/android-$API_LEVEL/android.jar"
if [ ! -f "$ANDROID_JAR" ]; then
  printf 'ERROR: missing %s\n' "$ANDROID_JAR" >&2
  exit 1
fi

D8_BIN=$(ls -1 "$SDK_ROOT"/build-tools/*/d8 2>/dev/null | tail -n 1 || true)
DX_BIN=$(ls -1 "$SDK_ROOT"/build-tools/*/dx 2>/dev/null | tail -n 1 || true)
if [ -z "$D8_BIN" ] && [ -z "$DX_BIN" ]; then
  printf 'ERROR: neither d8 nor dx found under %s/build-tools\n' "$SDK_ROOT" >&2
  exit 1
fi

BUILD_DIR=$(mktemp -d "${TMPDIR:-/tmp}/ble_bridge_build.XXXXXX")
trap 'rm -rf "$BUILD_DIR"' EXIT INT TERM

mkdir -p "$BUILD_DIR/classes"
javac -source 1.8 -target 1.8 -bootclasspath "$ANDROID_JAR" \
  -d "$BUILD_DIR/classes" \
  "$SCRIPT_DIR/BleScannerBridge.java"

if [ -n "$D8_BIN" ]; then
  "$D8_BIN" --min-api "$API_LEVEL" --lib "$ANDROID_JAR" \
    --output "$BUILD_DIR" \
    "$BUILD_DIR"/classes/com/local/blebridge/*.class
  cp "$BUILD_DIR/classes.dex" "$OUT_DEX"
else
  "$DX_BIN" --dex --output="$OUT_DEX" "$BUILD_DIR/classes"
fi

chmod 644 "$OUT_DEX"
printf 'Built %s (%s bytes)\n' "$OUT_DEX" "$(wc -c < "$OUT_DEX" | tr -d ' ')"
