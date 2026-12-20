"""Build, binary hygiene, and runtime staging checks for vendored adb_bridge."""

import os
import shutil
import struct
import subprocess
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADB_BRIDGE_DIR = os.path.join(
    REPO_ROOT, "deck", "lte", "qcsuper", "src", "qcsuper", "inputs", "adb_bridge"
)
ADB_BRIDGE_C = os.path.join(ADB_BRIDGE_DIR, "adb_bridge.c")
ADB_BRIDGE_BIN = os.path.join(ADB_BRIDGE_DIR, "adb_bridge")


def _find_c_compiler():
    for candidate in ("cc", "gcc", "clang"):
        path = shutil.which(candidate)
        if path:
            return path
    return None


class TestAdbBridgeBuildAndHygiene(unittest.TestCase):
    def test_source_zero_initializes_buffers_and_removes_su_and_tmp(self):
        with open(ADB_BRIDGE_C, "r", encoding="utf-8") as fh:
            src = fh.read()

        self.assertIn("char board_name[256] = {0};", src)
        self.assertIn("char system_version[256] = {0};", src)
        self.assertIn("/system/bin/getprop", src)
        self.assertIn("/vendor/lib64/libdiag.so", src)
        self.assertIn("/system/vendor/lib64/libdiag.so", src)
        self.assertIn("/vendor/lib/libdiag.so", src)
        self.assertIn("/system/vendor/lib/libdiag.so", src)

        self.assertNotIn("su -c", src)
        self.assertNotIn("LIBDIAG_TMPPATH", src)
        self.assertNotIn("/data/local/tmp", src)

    def test_compiles_with_strict_c99_warnings_as_errors(self):
        compiler = _find_c_compiler()
        if compiler is None:
            self.skipTest("No host C compiler (cc/gcc/clang) available")

        with tempfile.TemporaryDirectory(prefix="adb_bridge_build_") as tmpdir:
            out_bin = os.path.join(tmpdir, "adb_bridge_host")
            res = subprocess.run(
                [
                    compiler,
                    ADB_BRIDGE_C,
                    "-std=c99",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    "-fPIE",
                    "-pie",
                    "-ldl",
                    "-lpthread",
                    "-o",
                    out_bin,
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                res.returncode,
                0,
                f"Compilation failed:\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}",
            )
            with open(out_bin, "rb") as fh:
                data = fh.read()
            self.assertNotIn(b"su -c", data)
            self.assertNotIn(b"/data/local/tmp", data)

    def test_vendored_arm64_binary_elf_and_strings(self):
        with open(ADB_BRIDGE_BIN, "rb") as fh:
            data = fh.read()

        # ELF64 little-endian PIE (ET_DYN=3) for ARM64 (EM_AARCH64=183)
        self.assertEqual(data[:4], b"\x7fELF")
        self.assertEqual(data[4], 2, "Expected 64-bit ELF class")
        self.assertEqual(data[5], 1, "Expected little-endian ELF data encoding")
        e_type, e_machine = struct.unpack_from("<HH", data, 16)
        self.assertEqual(e_type, 3, "Expected PIE (ET_DYN) executable")
        self.assertEqual(e_machine, 183, "Expected ARM64 (EM_AARCH64)")

        self.assertIn(b"/system/bin/linker64\x00", data)
        self.assertIn(b"/system/bin/getprop\x00", data)
        self.assertIn(b"/vendor/lib64/libdiag.so\x00", data)
        self.assertIn(b"/system/vendor/lib64/libdiag.so\x00", data)

        self.assertNotIn(b"su -c", data)
        self.assertNotIn(b"/data/local/tmp", data)

    def test_in_process_staged_dlopen_cleans_up_temp_files(self):
        compiler = _find_c_compiler()
        if compiler is None:
            self.skipTest("No host C compiler (cc/gcc/clang) available")

        with tempfile.TemporaryDirectory(prefix="adb_bridge_stage_") as tmpdir:
            # Build a tiny dummy shared library exporting a test symbol
            dummy_c = os.path.join(tmpdir, "dummy_libdiag.c")
            dummy_so = os.path.join(tmpdir, "dummy_libdiag.so")
            with open(dummy_c, "w", encoding="utf-8") as fh:
                fh.write("int dummy_diag_symbol(void) { return 42; }\n")
            res_so = subprocess.run(
                [compiler, "-shared", "-fPIC", dummy_c, "-o", dummy_so],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res_so.returncode, 0, res_so.stderr)

            # Create an invalid (non-ELF) file to verify cleanup on dlopen failure
            bad_so = os.path.join(tmpdir, "bad_libdiag.so")
            with open(bad_so, "wb") as fh:
                fh.write(b"not-an-elf-binary")

            # Compile a test harness including adb_bridge.c (renaming its main)
            harness_c = os.path.join(tmpdir, "harness.c")
            harness_bin = os.path.join(tmpdir, "harness")
            with open(harness_c, "w", encoding="utf-8") as fh:
                fh.write(
                    '#define main adb_bridge_orig_main\n'
                    f'#include "{ADB_BRIDGE_C}"\n'
                    '#undef main\n'
                    'int main(int argc, char **argv) {\n'
                    '    if (argc != 3) return 2;\n'
                    '    void *h = dlopen_libdiag_staged(argv[1]);\n'
                    '    if (!h) return 3;\n'
                    '    int (*fn)(void) = (int (*)(void))dlsym(h, "dummy_diag_symbol");\n'
                    '    if (!fn || fn() != 42) { dlclose(h); return 4; }\n'
                    '    dlclose(h);\n'
                    '    if (dlopen_libdiag_staged(argv[2]) != NULL) return 5;\n'
                    '    if (dlopen_libdiag_staged("/nonexistent/libdiag.so") != NULL) return 6;\n'
                    '    return 0;\n'
                    '}\n'
                )

            res_h = subprocess.run(
                [
                    compiler,
                    harness_c,
                    "-std=c99",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    "-ldl",
                    "-lpthread",
                    "-o",
                    harness_bin,
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res_h.returncode, 0, res_h.stderr)

            before_tmp = set(
                n for n in os.listdir("/tmp") if n.startswith("adb_bridge_libdiag.")
            )
            res_run = subprocess.run(
                [harness_bin, dummy_so, bad_so],
                cwd=tmpdir,
                capture_output=True,
                text=True,
            )
            after_tmp = set(
                n for n in os.listdir("/tmp") if n.startswith("adb_bridge_libdiag.")
            )
            self.assertEqual(
                res_run.returncode,
                0,
                f"Harness failed (rc={res_run.returncode}): {res_run.stderr}",
            )
            self.assertEqual(
                after_tmp - before_tmp,
                set(),
                f"Leftover temp dirs in /tmp: {after_tmp - before_tmp}",
            )
            leftover_cwd = [
                n for n in os.listdir(tmpdir) if n.startswith("adb_bridge_libdiag.")
            ]
            self.assertEqual(leftover_cwd, [])


if __name__ == "__main__":
    unittest.main()
