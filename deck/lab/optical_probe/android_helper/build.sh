#!/usr/bin/env bash
# Offline Android SDK build script for com.local.camera2bridge (zero Gradle/Maven downloads).
#
# Requirements:
#   - ANDROID_HOME (or ANDROID_SDK_ROOT) with a platform (android-30..36) and build-tools
#   - JDK (javac, keytool)
#
# Output:
#   deck/lab/optical_probe/android_helper/build/camera2-bridge-debug.apk
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BUILD_DIR="${SCRIPT_DIR}/build"

ANDROID_SDK="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-/opt/android-sdk}}"
if [ ! -d "$ANDROID_SDK" ]; then
  echo "ERROR: Android SDK not found at $ANDROID_SDK (set ANDROID_HOME)." >&2
  exit 1
fi

# Pick the highest installed platform and build-tools automatically unless overridden.
PLATFORM_DIR="${ANDROID_PLATFORM_DIR:-$(find "${ANDROID_SDK}/platforms" -maxdepth 1 -mindepth 1 -type d -name 'android-*' | sort -V | tail -n 1)}"
BUILD_TOOLS_DIR="${ANDROID_BUILD_TOOLS_DIR:-$(find "${ANDROID_SDK}/build-tools" -maxdepth 1 -mindepth 1 -type d | sort -V | tail -n 1)}"

ANDROID_JAR="${PLATFORM_DIR}/android.jar"
AAPT2="${BUILD_TOOLS_DIR}/aapt2"
D8="${BUILD_TOOLS_DIR}/d8"
ZIPALIGN="${BUILD_TOOLS_DIR}/zipalign"
APKSIGNER="${BUILD_TOOLS_DIR}/apksigner"

for tool in "$ANDROID_JAR" "$AAPT2" "$D8" "$ZIPALIGN" "$APKSIGNER"; do
  if [ ! -e "$tool" ]; then
    echo "ERROR: Required Android SDK component missing: $tool" >&2
    exit 1
  fi
done

rm -rf \
  "${BUILD_DIR}/res_compiled" \
  "${BUILD_DIR}/gen" \
  "${BUILD_DIR}/classes" \
  "${BUILD_DIR}/dex" \
  "${BUILD_DIR}/unsigned.apk" \
  "${BUILD_DIR}/aligned.apk" \
  "${BUILD_DIR}/camera2-bridge-debug.apk" \
  "${BUILD_DIR}/camera2-bridge-debug.apk.idsig"
mkdir -p \
  "${BUILD_DIR}/res_compiled" \
  "${BUILD_DIR}/gen" \
  "${BUILD_DIR}/classes" \
  "${BUILD_DIR}/dex"

echo "[1/5] Compiling resources with aapt2..."
"$AAPT2" compile --dir "${SCRIPT_DIR}/src/main/res" -o "${BUILD_DIR}/res_compiled/res.zip"

echo "[2/5] Linking manifest and generating R.java..."
"$AAPT2" link \
  -I "$ANDROID_JAR" \
  --manifest "${SCRIPT_DIR}/AndroidManifest.xml" \
  --min-sdk-version 21 \
  --target-sdk-version 30 \
  --java "${BUILD_DIR}/gen" \
  -o "${BUILD_DIR}/unsigned.apk" \
  "${BUILD_DIR}/res_compiled/res.zip"

echo "[3/5] Compiling Java sources (Java 8 bytecode for Android 11 ART)..."
mapfile -t JAVA_SOURCES < <(
  find "${SCRIPT_DIR}/src/main/java" "${BUILD_DIR}/gen" -name '*.java' | sort
)
javac \
  -source 1.8 \
  -target 1.8 \
  -Xlint:-options \
  -classpath "$ANDROID_JAR" \
  -d "${BUILD_DIR}/classes" \
  "${JAVA_SOURCES[@]}"

echo "[4/5] Converting bytecode to DEX with d8..."
mapfile -t CLASS_FILES < <(find "${BUILD_DIR}/classes" -name '*.class' | sort)
"$D8" \
  --min-api 21 \
  --lib "$ANDROID_JAR" \
  --output "${BUILD_DIR}/dex" \
  "${CLASS_FILES[@]}"

echo "[5/5] Packaging, zipaligning, and signing debug APK..."
(cd "${BUILD_DIR}/dex" && jar uf "${BUILD_DIR}/unsigned.apk" classes.dex)
"$ZIPALIGN" -f -p 4 "${BUILD_DIR}/unsigned.apk" "${BUILD_DIR}/aligned.apk"

KEYSTORE="${KEYSTORE_PATH:-${HOME:-/tmp}/.ghostdeck-camera2-bridge/debug.keystore}"
mkdir -p "$(dirname "$KEYSTORE")"
if [ ! -f "$KEYSTORE" ]; then
  keytool -genkeypair \
    -keystore "$KEYSTORE" \
    -storepass android \
    -keypass android \
    -alias androiddebugkey \
    -keyalg RSA \
    -keysize 2048 \
    -validity 10000 \
    -dname "CN=GhostDeck Lab,O=Local,C=US" >/dev/null 2>&1
fi
chmod 0600 "$KEYSTORE"

OUT_APK="${BUILD_DIR}/camera2-bridge-debug.apk"
"$APKSIGNER" sign \
  --ks "$KEYSTORE" \
  --ks-pass pass:android \
  --key-pass pass:android \
  --ks-key-alias androiddebugkey \
  --out "$OUT_APK" \
  "${BUILD_DIR}/aligned.apk"

"$APKSIGNER" verify "$OUT_APK"
echo "Built and verified APK: $OUT_APK"
