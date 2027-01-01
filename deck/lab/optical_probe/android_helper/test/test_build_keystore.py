#!/usr/bin/env python3
"""Tests for persistent debug keystore handling in android_helper/build.sh."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

HELPER_DIR = Path(__file__).resolve().parent.parent
BUILD_SH = HELPER_DIR / "build.sh"


def _write_executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


class TestBuildKeystorePersistence(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="optical_build_ks_test_"))
        self.helper_copy = self.tmpdir / "android_helper"
        shutil.copytree(
            HELPER_DIR,
            self.helper_copy,
            ignore=shutil.ignore_patterns("build"),
        )
        self.sdk_root = self.tmpdir / "android-sdk"
        self.stub_bin = self.tmpdir / "stub_bin"
        self.keytool_log = self.tmpdir / "keytool_calls.log"
        self._install_stub_toolchain()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _install_stub_toolchain(self) -> None:
        platform_dir = self.sdk_root / "platforms" / "android-35"
        platform_dir.mkdir(parents=True, exist_ok=True)
        (platform_dir / "android.jar").write_bytes(b"stub-android-jar")

        build_tools = self.sdk_root / "build-tools" / "35.0.0"
        _write_executable(
            build_tools / "aapt2",
            """#!/usr/bin/env bash
set -euo pipefail
subcmd="$1"
shift
out=""
java_dir=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift 2 ;;
    --java) java_dir="$2"; shift 2 ;;
    *) shift ;;
  esac
done
if [ -n "$java_dir" ]; then
  mkdir -p "$java_dir/com/local/camera2bridge"
  printf 'package com.local.camera2bridge; public final class R {}\\n' > "$java_dir/com/local/camera2bridge/R.java"
fi
if [ -n "$out" ]; then
  mkdir -p "$(dirname "$out")"
  printf 'stub-%s\\n' "$subcmd" > "$out"
fi
""",
        )
        _write_executable(
            build_tools / "d8",
            """#!/usr/bin/env bash
set -euo pipefail
out_dir=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --output) out_dir="$2"; shift 2 ;;
    *) shift ;;
  esac
done
mkdir -p "$out_dir"
printf 'stub-dex\\n' > "$out_dir/classes.dex"
""",
        )
        _write_executable(
            build_tools / "zipalign",
            """#!/usr/bin/env bash
set -euo pipefail
in_file="${@: -2:1}"
out_file="${@: -1}"
cp "$in_file" "$out_file"
""",
        )
        _write_executable(
            build_tools / "apksigner",
            """#!/usr/bin/env bash
set -euo pipefail
subcmd="$1"
shift
if [ "$subcmd" = "sign" ]; then
  ks=""
  out=""
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --ks) ks="$2"; shift 2 ;;
      --out) out="$2"; shift 2 ;;
      --ks-pass|--key-pass|--ks-key-alias) shift 2 ;;
      *) shift ;;
    esac
  done
  test -f "$ks"
  printf 'signed-with:%s\\n' "$(cat "$ks")" > "$out"
elif [ "$subcmd" = "verify" ]; then
  test -f "$1"
fi
""",
        )

        _write_executable(
            self.stub_bin / "javac",
            """#!/usr/bin/env bash
set -euo pipefail
out_dir=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -d) out_dir="$2"; shift 2 ;;
    *) shift ;;
  esac
done
mkdir -p "$out_dir"
printf 'stub-class\\n' > "$out_dir/Stub.class"
""",
        )
        _write_executable(
            self.stub_bin / "jar",
            """#!/usr/bin/env bash
set -euo pipefail
exit 0
""",
        )
        _write_executable(
            self.stub_bin / "keytool",
            """#!/usr/bin/env bash
set -euo pipefail
ks=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -keystore) ks="$2"; shift 2 ;;
    *) shift ;;
  esac
done
printf 'call\\n' >> "$KEYTOOL_LOG"
head -c 32 /dev/urandom > "$ks"
""",
        )

    def _build_env(self, *, home: str, keystore_path: str | None) -> dict[str, str]:
        env = os.environ.copy()
        env["ANDROID_HOME"] = str(self.sdk_root)
        env["PATH"] = f"{self.stub_bin}:{env.get('PATH', '')}"
        env["KEYTOOL_LOG"] = str(self.keytool_log)
        env["HOME"] = home
        if keystore_path is None:
            env.pop("KEYSTORE_PATH", None)
        else:
            env["KEYSTORE_PATH"] = keystore_path
        return env

    def _run_build(self, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(self.helper_copy / "build.sh")],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
            check=False,
        )

    def test_build_sh_syntax_and_keystore_contract(self) -> None:
        syntax = subprocess.run(
            ["bash", "-n", str(BUILD_SH)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(syntax.returncode, 0, syntax.stderr)

        script = BUILD_SH.read_text(encoding="utf-8")
        self.assertIn("KEYSTORE_PATH", script)
        self.assertIn(".ghostdeck-camera2-bridge/debug.keystore", script)
        self.assertNotIn('KEYSTORE="${BUILD_DIR}/debug.keystore"', script)
        self.assertNotIn('rm -rf "$BUILD_DIR"', script)
        self.assertIn('mkdir -p "$(dirname "$KEYSTORE")"', script)
        self.assertIn('if [ ! -f "$KEYSTORE" ]; then', script)
        self.assertIn('chmod 0600 "$KEYSTORE"', script)

    def test_keystore_persisted_and_reused_across_rebuilds(self) -> None:
        ks_path = self.tmpdir / "persisted_ks" / "debug.keystore"
        env = self._build_env(home="", keystore_path=str(ks_path))

        run1 = self._run_build(env)
        self.assertEqual(run1.returncode, 0, f"run1 failed:\n{run1.stderr}")
        self.assertTrue(ks_path.is_file())
        st1 = ks_path.stat()
        self.assertEqual(stat.S_IMODE(st1.st_mode), 0o600)
        bytes1 = ks_path.read_bytes()
        self.assertGreater(len(bytes1), 0)

        run2 = self._run_build(env)
        self.assertEqual(run2.returncode, 0, f"run2 failed:\n{run2.stderr}")
        st2 = ks_path.stat()
        self.assertEqual(st1.st_ino, st2.st_ino)
        self.assertEqual(bytes1, ks_path.read_bytes())
        self.assertEqual(stat.S_IMODE(st2.st_mode), 0o600)

        calls = self.keytool_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(calls), 1, "keytool should run only on initial keystore creation")

        apk_path = self.helper_copy / "build" / "camera2-bridge-debug.apk"
        self.assertTrue(apk_path.is_file())

    def test_custom_keystore_inside_build_dir_survives_rebuild(self) -> None:
        ks_path = self.helper_copy / "build" / "debug.keystore"
        env = self._build_env(home="", keystore_path=str(ks_path))

        run1 = self._run_build(env)
        self.assertEqual(run1.returncode, 0, f"run1 failed:\n{run1.stderr}")
        self.assertTrue(ks_path.is_file())
        st1 = ks_path.stat()
        bytes1 = ks_path.read_bytes()

        run2 = self._run_build(env)
        self.assertEqual(run2.returncode, 0, f"run2 failed:\n{run2.stderr}")
        st2 = ks_path.stat()
        self.assertEqual(st1.st_ino, st2.st_ino)
        self.assertEqual(bytes1, ks_path.read_bytes())
        self.assertEqual(stat.S_IMODE(st2.st_mode), 0o600)
        calls = self.keytool_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(calls), 1)

    def test_default_keystore_uses_home_directory(self) -> None:
        fake_home = self.tmpdir / "fake_home"
        fake_home.mkdir()
        expected_ks = fake_home / ".ghostdeck-camera2-bridge" / "debug.keystore"
        env = self._build_env(home=str(fake_home), keystore_path=None)

        run1 = self._run_build(env)
        self.assertEqual(run1.returncode, 0, f"run1 failed:\n{run1.stderr}")
        self.assertTrue(expected_ks.is_file())
        st1 = expected_ks.stat()
        self.assertEqual(stat.S_IMODE(st1.st_mode), 0o600)
        bytes1 = expected_ks.read_bytes()

        run2 = self._run_build(env)
        self.assertEqual(run2.returncode, 0, f"run2 failed:\n{run2.stderr}")
        st2 = expected_ks.stat()
        self.assertEqual(st1.st_ino, st2.st_ino)
        self.assertEqual(bytes1, expected_ks.read_bytes())
        calls = self.keytool_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
