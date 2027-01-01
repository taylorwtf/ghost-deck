"""Host C unit tests, source-to-binary freshness, and adb.py regression tests for adb_bridge."""

import functools
import hashlib
import importlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QCSUPER_SRC_DIR = os.path.join(REPO_ROOT, "deck", "lte", "qcsuper", "src")
ADB_BRIDGE_DIR = os.path.join(
    QCSUPER_SRC_DIR, "qcsuper", "inputs", "adb_bridge"
)
LAB_DIR = os.path.join(REPO_ROOT, "deck", "lab")

EXPECTED_HELPER_SOURCES = (
    "adb_bridge_clients.c",
    "adb_bridge_clients.h",
    "adb_bridge_diag.c",
    "adb_bridge_diag.h",
)


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _missing_dependency_stubs():
    """Return minimal stubs for optional third-party modules absent in test env."""
    stubs = {}

    try:
        importlib.import_module("crcmod")
    except ImportError:
        crcmod_mod = types.ModuleType("crcmod")
        crcmod_mod.mkCrcFun = lambda *args, **kwargs: (lambda data: 0)
        stubs["crcmod"] = crcmod_mod

    try:
        importlib.import_module("usb.core")
        importlib.import_module("usb.util")
    except ImportError:
        usb_mod = types.ModuleType("usb")
        usb_core = types.ModuleType("usb.core")
        usb_util = types.ModuleType("usb.util")

        class _USBError(Exception):
            pass

        usb_core.USBError = _USBError
        usb_core.find = lambda *args, **kwargs: None
        usb_core.Device = object
        usb_core.Configuration = object
        usb_core.Interface = object
        usb_core.Endpoint = object

        usb_util.dispose_resources = lambda *args, **kwargs: None
        usb_util.find_descriptor = lambda *args, **kwargs: None
        usb_util.endpoint_direction = lambda *args, **kwargs: 0
        usb_util.ENDPOINT_IN = 0x80
        usb_util.ENDPOINT_OUT = 0x00

        usb_mod.core = usb_core
        usb_mod.util = usb_util
        stubs["usb"] = usb_mod
        stubs["usb.core"] = usb_core
        stubs["usb.util"] = usb_util

    return stubs


class TestAdbBridgeModularAndFreshness(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_sys_path = list(sys.path)
        for path in (QCSUPER_SRC_DIR, LAB_DIR):
            if path not in sys.path:
                sys.path.insert(0, path)

        cls._stubs = _missing_dependency_stubs()
        cls._patcher = mock.patch.dict(sys.modules, cls._stubs)
        cls._patcher.start()

        cls.adb_mod = importlib.import_module("qcsuper.inputs.adb")
        cls.probe_mod = importlib.import_module("standalone_diag_probe")

    @classmethod
    def tearDownClass(cls):
        cls._patcher.stop()
        sys.path[:] = cls._orig_sys_path

    def test_host_c_unit_tests_compile_with_werror_and_pass(self):
        host_cc = shutil.which("cc") or shutil.which("clang")
        if not host_cc:
            self.skipTest("No host C compiler (cc or clang) available")

        with tempfile.TemporaryDirectory() as tmpdir:
            test_bin = os.path.join(tmpdir, "test_adb_bridge")
            res = subprocess.run(
                [
                    "make",
                    "-C",
                    ADB_BRIDGE_DIR,
                    "test",
                    f"HOST_CC={host_cc}",
                    f"TEST_BIN={test_bin}",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
            )
            self.assertEqual(
                res.returncode,
                0,
                f"Host C unit tests failed:\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}",
            )
            self.assertIn("All adb_bridge host C unit tests passed.", res.stdout)

    def test_committed_binary_and_all_c_sources_match_manifest(self):
        manifest_path = os.path.join(ADB_BRIDGE_DIR, "adb_bridge.manifest.json")
        binary_path = os.path.join(ADB_BRIDGE_DIR, "adb_bridge")
        source_path = os.path.join(ADB_BRIDGE_DIR, "adb_bridge.c")

        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)

        self.assertEqual(manifest["source_file"], "adb_bridge.c")
        self.assertEqual(manifest["binary_file"], "adb_bridge")
        self.assertEqual(manifest["target_arch"], "aarch64")
        self.assertEqual(manifest["source_sha256"], _sha256_file(source_path))
        self.assertEqual(manifest["binary_sha256"], _sha256_file(binary_path))
        self.assertEqual(
            self.probe_mod.extract_embedded_source_sha256(binary_path),
            manifest["source_sha256"],
        )

        helper_sources = manifest.get("helper_sources")
        self.assertIsInstance(helper_sources, dict)
        self.assertEqual(
            sorted(helper_sources.keys()),
            sorted(EXPECTED_HELPER_SOURCES),
        )
        for rel_name, expected_sha in helper_sources.items():
            helper_path = os.path.join(ADB_BRIDGE_DIR, rel_name)
            self.assertTrue(
                os.path.isfile(helper_path),
                f"Missing helper source {helper_path}",
            )
            self.assertEqual(
                _sha256_file(helper_path),
                expected_sha,
                f"Helper source {rel_name} modified without rebuilding adb_bridge",
            )

        freshness = self.probe_mod.verify_adb_bridge_freshness(
            binary_path,
            manifest_path=manifest_path,
            source_path=source_path,
        )
        self.assertTrue(freshness["verified"])

    def test_freshness_fails_when_source_or_helper_modified_without_rebuild(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            for name in ("adb_bridge", "adb_bridge.c", "adb_bridge.manifest.json") + EXPECTED_HELPER_SOURCES:
                shutil.copy2(os.path.join(ADB_BRIDGE_DIR, name), os.path.join(tmpdir, name))

            bin_copy = os.path.join(tmpdir, "adb_bridge")
            src_copy = os.path.join(tmpdir, "adb_bridge.c")
            manifest_copy = os.path.join(tmpdir, "adb_bridge.manifest.json")
            helper_copy = os.path.join(tmpdir, "adb_bridge_clients.c")

            # Baseline copy passes.
            self.assertTrue(
                self.probe_mod.verify_adb_bridge_freshness(
                    bin_copy, manifest_path=manifest_copy, source_path=src_copy
                )["verified"]
            )

            # Mutating helper source fails freshness check.
            orig_helper = open(helper_copy, "rb").read()
            with open(helper_copy, "ab") as fh:
                fh.write(b"\n/* helper drift */\n")
            with self.assertRaises(self.probe_mod.BridgeFreshnessError):
                self.probe_mod.verify_adb_bridge_freshness(
                    bin_copy, manifest_path=manifest_copy, source_path=src_copy
                )
            with open(helper_copy, "wb") as fh:
                fh.write(orig_helper)

            # Mutating adb_bridge.c fails freshness check.
            with open(src_copy, "ab") as fh:
                fh.write(b"\n/* main source drift */\n")
            with self.assertRaises(self.probe_mod.BridgeFreshnessError):
                self.probe_mod.verify_adb_bridge_freshness(
                    bin_copy, manifest_path=manifest_copy, source_path=src_copy
                )

    def test_makefile_requires_ndk_or_cc_without_hardcoded_path(self):
        with open(os.path.join(ADB_BRIDGE_DIR, "Makefile"), "r", encoding="utf-8") as fh:
            makefile_text = fh.read()
        self.assertIn("ANDROID_NDK_HOME", makefile_text)
        self.assertNotIn("/home/", makefile_text)

        env = dict(os.environ)
        env.pop("ANDROID_NDK_HOME", None)
        env.pop("ANDROID_NDK_ROOT", None)
        env.pop("CC", None)

        res = subprocess.run(
            ["make", "-B", "-C", ADB_BRIDGE_DIR, "adb_bridge"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("ANDROID_NDK_HOME", res.stderr)

    def test_adb_connector_drop_privileges_and_negative_gps_parsing(self):
        conn = self.adb_mod.AdbConnector.__new__(self.adb_mod.AdbConnector)
        conn._disposed = True
        conn.adb_exe = "adb"
        conn.adb_host = "localhost"
        conn.su_command = "%s"
        conn.can_use_exec_out = True
        conn.ADB_TIMEOUT = 10

        fake_proc = types.SimpleNamespace(
            stdout=iter(["Connection to Diag established\n"]),
            terminate=mock.MagicMock(),
        )
        drop_mock = mock.MagicMock()

        with mock.patch.object(conn, "adb_shell"), \
             mock.patch.object(self.adb_mod, "run_safe"), \
             mock.patch.object(self.adb_mod, "drop_privileges", drop_mock), \
             mock.patch.object(self.adb_mod, "Popen", return_value=fake_proc) as popen_mock, \
             mock.patch.object(self.adb_mod, "socket", return_value=mock.MagicMock()):
            conn._relaunch_adb_bridge()

        preexec_fn = popen_mock.call_args.kwargs["preexec_fn"]
        self.assertIsInstance(preexec_fn, functools.partial)
        preexec_fn()
        drop_mock.assert_called_once_with(True)

        dumpsys_out = (
            b"Last Known Locations:\n"
            b"  gps: Location[gps -33.868820,-151.209290 hAcc=5 et=+1m]\n"
        )
        fake_res = types.SimpleNamespace(stdout=dumpsys_out, stderr=b"", returncode=0)
        with mock.patch.object(self.adb_mod, "run_safe", return_value=fake_res):
            lat, lng = conn.get_gps_location()
        self.assertEqual((lat, lng), (-33.86882, -151.20929))


if __name__ == "__main__":
    unittest.main()
