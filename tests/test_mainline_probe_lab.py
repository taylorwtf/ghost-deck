"""Offline unit tests for deck/lab/mainline_probe/."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab import mainline_probe as pkg
from deck.lab.mainline_probe import (
    artifacts,
    feasibility_matrix,
    ledger,
    lte_parity_gate,
    probe,
    ram_boot,
    stages,
)
from deck.lab.runtime import ENV_RUNTIME_ROOT, LabInstanceLock


class TestMainlineProbeOptInAndRuntime(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="mainline_probe_test_")
        self.runtime_root = os.path.join(self.tmpdir, "lab_runtime")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_without_opt_in_exits_standby_with_zero_side_effects(self) -> None:
        env = {ENV_RUNTIME_ROOT: self.runtime_root}
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = probe.main(["status"], env=env)
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["status"], pkg.STATUS_STANDBY)
        self.assertEqual(data["reason"], pkg.STANDBY_OPT_IN_REQUIRED)
        # Zero side effects: runtime root must not be created
        self.assertFalse(os.path.exists(self.runtime_root))

    def test_opt_in_requires_exact_one(self) -> None:
        for val in ("", "0", "true", "yes", "2"):
            res = probe.execute_probe(
                "validate",
                env={pkg.ENV_OPT_IN: val, ENV_RUNTIME_ROOT: self.runtime_root},
            )
            self.assertEqual(res["status"], pkg.STATUS_STANDBY)
            self.assertEqual(res["reason"], pkg.STANDBY_OPT_IN_REQUIRED)
        self.assertFalse(os.path.exists(self.runtime_root))

    def test_lock_contention_returns_standby_cleanly(self) -> None:
        env = {pkg.ENV_OPT_IN: "1", ENV_RUNTIME_ROOT: self.runtime_root}
        lock_path = Path(self.runtime_root) / pkg.MODULE_NAME / "mainline_probe.lock"
        holder = LabInstanceLock(lock_path)
        self.assertTrue(holder.try_acquire().acquired)
        try:
            res = probe.execute_probe("validate", env=env)
            self.assertEqual(res["status"], pkg.STATUS_STANDBY)
            self.assertEqual(res["reason"], pkg.STANDBY_LOCK_CONTENDED)
        finally:
            holder.release()

    def test_opted_in_run_writes_bounded_jsonl_log(self) -> None:
        env = {pkg.ENV_OPT_IN: "1", ENV_RUNTIME_ROOT: self.runtime_root}
        res = probe.execute_probe("validate", env=env)
        self.assertEqual(res["status"], pkg.STATUS_OK)
        log_file = Path(self.runtime_root) / pkg.MODULE_NAME / "mainline_probe.jsonl"
        self.assertTrue(log_file.is_file())
        entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["action"], "validate")
        self.assertEqual(entries[0]["status"], pkg.STATUS_OK)


class TestOfflineDtsAndManifestValidation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="mainline_artifacts_test_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_repo_dts_draft_passes_validation(self) -> None:
        res = artifacts.validate_dts_draft()
        self.assertTrue(res["valid"], msg=f"DTS validation errors: {res['errors']}")
        self.assertGreaterEqual(res["metrics"]["unverified_markers"], 3)
        self.assertGreaterEqual(res["metrics"]["verified_markers"], 2)

    def test_dts_validator_catches_syntax_and_missing_bindings(self) -> None:
        bad_dts = Path(self.tmpdir) / "bad.dts"
        bad_dts.write_text("/ { model = \"broken\";\n", encoding="utf-8")
        res = artifacts.validate_dts_draft(bad_dts)
        self.assertFalse(res["valid"])
        joined = " ".join(res["errors"])
        self.assertIn("/dts-v1/;", joined)
        self.assertIn("Unclosed", joined)
        self.assertIn("a506_zap", joined)
        self.assertIn("goodix", joined)

    def test_repo_nt51021b_manifest_passes_validation(self) -> None:
        res = artifacts.validate_panel_manifest()
        self.assertTrue(res["valid"], msg=f"Manifest validation errors: {res['errors']}")
        self.assertEqual(res["metrics"]["controller"], "NT51021B")
        self.assertGreaterEqual(res["metrics"]["assumption_count"], 2)

    def test_panel_manifest_validator_rejects_fabricated_init_commands(self) -> None:
        bad_manifest = Path(self.tmpdir) / "bad_manifest.json"
        data = json.loads(pkg.PANEL_MANIFEST_PATH.read_text(encoding="utf-8"))
        data["init_sequence_placeholders"]["on_commands"] = ["0x11"]
        bad_manifest.write_text(json.dumps(data), encoding="utf-8")
        res = artifacts.validate_panel_manifest(bad_manifest)
        self.assertFalse(res["valid"])
        self.assertTrue(any("ZERO-MOCK" in e for e in res["errors"]))


class TestRamBootHarnessSafety(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="mainline_ramboot_test_")
        self.img_path = Path(self.tmpdir) / "lk2nd-msm8953.img"
        self.img_bytes = b"ANDROID!test-lk2nd-ram-image-payload"
        self.img_path.write_bytes(self.img_bytes)
        self.img_sha256 = hashlib.sha256(self.img_bytes).hexdigest()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_forbidden_fastboot_commands_are_rejected(self) -> None:
        forbidden_cases = [
            ["fastboot", "flash", "boot", str(self.img_path)],
            ["fastboot", "flash", "recovery", str(self.img_path)],
            ["fastboot", "flash", "modem", str(self.img_path)],
            ["fastboot", "flash", "misc", str(self.img_path)],
            ["fastboot", "erase", "misc"],
            ["fastboot", "erase", "boot"],
            ["fastboot", "format", "userdata"],
            ["fastboot", "flashall"],
            ["fastboot", "update", "rom.zip"],
            ["fastboot", "flashing", "unlock"],
            ["fastboot", "oem", "unlock"],
            ["fastboot", "set_active", "a"],
            ["fastboot", "-w", "boot", str(self.img_path)],
            ["fastboot", "boot", "misc"],
            ["fastboot", "boot", "recovery"],
            ["fastboot", "flash:raw", "boot", str(self.img_path)],
        ]
        for argv in forbidden_cases:
            ok, reason = ram_boot.validate_fastboot_argv(argv)
            self.assertFalse(ok, msg=f"Expected rejection for {argv}, got OK ({reason})")

    def test_allowed_ram_only_fastboot_commands(self) -> None:
        allowed_cases = [
            ["fastboot", "devices"],
            ["fastboot", "devices", "-l"],
            ["fastboot", "getvar", "product"],
            ["fastboot", "boot", str(self.img_path)],
            ["fastboot", "-s", "29c95dba", "boot", str(self.img_path)],
            ["fastboot", "--version"],
        ]
        for argv in allowed_cases:
            ok, reason = ram_boot.validate_fastboot_argv(argv)
            self.assertTrue(ok, msg=f"Expected allow for {argv}, got rejected: {reason}")

    def test_missing_image_or_checksum_returns_standby(self) -> None:
        res_no_img = ram_boot.run_ram_boot(image_path=None)
        self.assertEqual(res_no_img["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_no_img["reason"], pkg.STANDBY_IMAGE_MISSING)

        res_missing_file = ram_boot.run_ram_boot(
            image_path=os.path.join(self.tmpdir, "absent.img"),
            expected_sha256=self.img_sha256,
        )
        self.assertEqual(res_missing_file["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_missing_file["reason"], pkg.STANDBY_IMAGE_MISSING)

        res_no_sha = ram_boot.run_ram_boot(image_path=self.img_path)
        self.assertEqual(res_no_sha["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_no_sha["reason"], pkg.STANDBY_CHECKSUM_MISSING)

    def test_checksum_mismatch_and_symlink_are_rejected_before_fastboot(self) -> None:
        mock_runner = mock.MagicMock()
        res_bad = ram_boot.run_ram_boot(
            image_path=self.img_path,
            expected_sha256="0" * 64,
            runner=mock_runner,
        )
        self.assertEqual(res_bad["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_bad["reason"], pkg.FAIL_CHECKSUM_MISMATCH)
        mock_runner.assert_not_called()

        sym_img = Path(self.tmpdir) / "sym.img"
        os.symlink(self.img_path, sym_img)
        res_sym = ram_boot.run_ram_boot(
            image_path=sym_img,
            expected_sha256=self.img_sha256,
            runner=mock_runner,
        )
        self.assertEqual(res_sym["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_sym["reason"], pkg.FAIL_UNSAFE_IMAGE_PATH)
        mock_runner.assert_not_called()

    def test_manifest_verification_and_dry_run(self) -> None:
        manifest = Path(self.tmpdir) / "lk2nd.sha256"
        manifest.write_text(f"{self.img_sha256}  lk2nd-msm8953.img\n", encoding="utf-8")
        res = ram_boot.run_ram_boot(
            image_path=self.img_path,
            manifest_path=manifest,
            dry_run=True,
        )
        self.assertEqual(res["status"], pkg.STATUS_OK)
        self.assertEqual(res["reason"], "DRY_RUN_VERIFIED")
        self.assertFalse(res["executed"])
        self.assertEqual(res["command"][1], "boot")

    def test_missing_fastboot_or_no_device_returns_standby(self) -> None:
        with mock.patch("shutil.which", return_value=None):
            res = ram_boot.run_ram_boot(
                image_path=self.img_path,
                expected_sha256=self.img_sha256,
                fastboot_bin="fastboot",
            )
        self.assertEqual(res["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res["reason"], pkg.STANDBY_FASTBOOT_MISSING)

        def fake_no_dev(argv, **_kwargs):
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        with mock.patch("shutil.which", return_value="/usr/bin/fastboot"):
            res_nd = ram_boot.run_ram_boot(
                image_path=self.img_path,
                expected_sha256=self.img_sha256,
                runner=fake_no_dev,
            )
        self.assertEqual(res_nd["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_nd["reason"], pkg.STANDBY_NO_DEVICE)

    def test_ram_boot_invokes_only_fastboot_boot_when_verified(self) -> None:
        calls = []

        def fake_runner(argv, **_kwargs):
            calls.append(list(argv))
            if argv[1] == "devices":
                return subprocess.CompletedProcess(argv, 0, stdout="29c95dba\tfastboot\n", stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout="Sending 'boot.img'... OKAY\n", stderr="")

        with mock.patch("shutil.which", return_value="/usr/bin/fastboot"):
            res = ram_boot.run_ram_boot(
                image_path=self.img_path,
                expected_sha256=self.img_sha256,
                serial="29c95dba",
                runner=fake_runner,
            )

        self.assertEqual(res["status"], pkg.STATUS_OK)
        self.assertEqual(res["reason"], "RAM_BOOT_DISPATCHED")
        self.assertTrue(res["executed"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], ["/usr/bin/fastboot", "devices"])
        self.assertEqual(
            calls[1],
            ["/usr/bin/fastboot", "-s", "29c95dba", "boot", str(self.img_path.resolve())],
        )


class TestLteParityGate(unittest.TestCase):
    def test_no_observation_returns_standby_zero_mock(self) -> None:
        res = lte_parity_gate.evaluate_lte_parity(
            observation=None,
            endpoint_scan={"qmi_endpoints": [], "diag_present": False, "diag_path": "/dev/diag"},
        )
        self.assertEqual(res["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res["verdict"], pkg.VERDICT_STANDBY)
        self.assertEqual(res["reason"], pkg.STANDBY_NO_LIVE_QMI_OBSERVATION)
        self.assertFalse(res["graduation_allowed"])

    def test_qmi_complete_without_diag_flags_blocking_gap(self) -> None:
        obs = {
            "qmi_fields": {
                "pci": 208,
                "earfcn": 2000,
                "tac": 12345,
                "band": "B7",
                "rsrp": -95,
                "rsrq": -10,
                "rssi": -68,
            },
            "diag_frames": {},
        }
        res = lte_parity_gate.evaluate_lte_parity(observation=obs)
        self.assertEqual(res["status"], pkg.STATUS_FAIL)
        self.assertEqual(res["verdict"], pkg.VERDICT_FAIL_DIAG_GAP_BLOCKING)
        self.assertFalse(res["graduation_allowed"])
        self.assertTrue(res["diag_backport_required"])
        self.assertEqual(sorted(res["missing_diag_frames"]), ["0xB0C0", "0xB112"])

    def test_qmi_complete_with_explicit_operator_waiver_passes(self) -> None:
        obs = {
            "qmi_fields": {
                "pci": 367,
                "earfcn": 2000,
                "cell_id": 99999,
                "band": "B7",
                "rsrp": -98,
                "rsrq": -11,
                "rssi": -70,
            },
            "diag_frames": {},
        }
        res = lte_parity_gate.evaluate_lte_parity(
            observation=obs,
            allow_qmi_only_waiver=True,
        )
        self.assertEqual(res["status"], pkg.STATUS_OK)
        self.assertEqual(res["verdict"], pkg.VERDICT_PASS_QMI_ONLY_WAIVED)
        self.assertTrue(res["graduation_allowed"])
        self.assertTrue(res["diag_gap_acknowledged"])

    def test_qmi_incomplete_fails(self) -> None:
        obs = {
            "qmi_fields": {"pci": 208, "earfcn": 2000},
            "diag_frames": {"0xB0C0": 10, "0xB112": 20},
        }
        res = lte_parity_gate.evaluate_lte_parity(observation=obs)
        self.assertEqual(res["status"], pkg.STATUS_FAIL)
        self.assertEqual(res["verdict"], pkg.VERDICT_FAIL_QMI_FIELDS_INCOMPLETE)
        self.assertIn("band", res["missing_qmi_fields"])
        self.assertIn("rsrp", res["missing_qmi_fields"])
        self.assertIn("tac|cell_id|enodeb", res["missing_qmi_fields"])

    def test_full_qmi_and_diag_parity_passes(self) -> None:
        obs = {
            "qmi_fields": {
                "pci": 208,
                "earfcn": 2000,
                "tac": 4321,
                "band": "B7",
                "rsrp": -92,
                "rsrq": -9,
                "rssi": -65,
            },
            "diag_frames": {"0xB0C0": 14, "0xB112": 32},
        }
        res = lte_parity_gate.evaluate_lte_parity(observation=obs)
        self.assertEqual(res["status"], pkg.STATUS_OK)
        self.assertEqual(res["verdict"], pkg.VERDICT_PASS_QMI_AND_DIAG_PARITY)
        self.assertTrue(res["graduation_allowed"])
        self.assertFalse(res["diag_backport_required"])
        self.assertEqual(res["missing_diag_frames"], [])


class TestFeasibilityMatrixAndIsolation(unittest.TestCase):
    def test_matrix_separates_verified_and_unverified_and_has_4_checks(self) -> None:
        matrix = feasibility_matrix.build_feasibility_matrix()
        verified_ids = {item["id"] for item in matrix["verified_facts"]}
        unverified_ids = {item["id"] for item in matrix["unverified_capabilities"]}
        self.assertEqual(
            verified_ids,
            {
                "a506_zap_pil_blobs",
                "goodix_ts_input",
                "stock_fastboot_workflow",
                "diagchar_lte_dependence",
            },
        )
        self.assertTrue(
            {
                "lk2nd_ram_execution",
                "nt51021b_drm_init",
                "wcn36xx_enumeration",
                "qmi_vs_diag_lte_parity",
            }.issubset(unverified_ids)
        )
        self.assertEqual(len(matrix["real_signal_verification_plan"]), 4)
        self.assertTrue(matrix["graduation_criteria"]["all_four_real_signal_checks_required"])

    def test_no_binary_blobs_in_mainline_probe_package(self) -> None:
        forbidden_exts = {".img", ".mbn", ".mdt", ".b00", ".b01", ".b02", ".dtb", ".bin", ".elf"}
        for path in pkg.PACKAGE_DIR.rglob("*"):
            if path.is_file():
                self.assertNotIn(
                    path.suffix.lower(),
                    forbidden_exts,
                    msg=f"Proprietary/binary artifact must never be committed: {path}",
                )


class TestAncestorSymlinksAndSerialDiscovery(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="mainline_security_test_")
        self.real_dir = Path(self.tmpdir) / "real_images"
        self.real_dir.mkdir()
        self.img_path = self.real_dir / "lk2nd-msm8953.img"
        self.img_bytes = b"ANDROID!tb-x704v-lk2nd-image"
        self.img_path.write_bytes(self.img_bytes)
        self.img_sha256 = hashlib.sha256(self.img_bytes).hexdigest()
        self.manifest_path = self.real_dir / "lk2nd.sha256"
        self.manifest_path.write_text(
            f"{self.img_sha256}  lk2nd-msm8953.img\n",
            encoding="utf-8",
        )
        self.sym_parent = Path(self.tmpdir) / "sym_parent"
        os.symlink(self.real_dir, self.sym_parent)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_symlinked_parent_dir_on_image_fails_with_unsafe_path_and_never_runs_fastboot(self) -> None:
        mock_runner = mock.MagicMock()
        sym_image_path = self.sym_parent / "lk2nd-msm8953.img"
        res = ram_boot.run_ram_boot(
            image_path=sym_image_path,
            expected_sha256=self.img_sha256,
            runner=mock_runner,
        )
        self.assertEqual(res["status"], pkg.STATUS_FAIL)
        self.assertEqual(res["reason"], pkg.FAIL_UNSAFE_IMAGE_PATH)
        self.assertFalse(res["executed"])
        mock_runner.assert_not_called()

    def test_symlinked_parent_dir_on_manifest_fails_with_unsafe_path_and_never_runs_fastboot(self) -> None:
        mock_runner = mock.MagicMock()
        sym_manifest_path = self.sym_parent / "lk2nd.sha256"
        self.assertIsNone(
            ram_boot.load_expected_sha256_from_manifest(sym_manifest_path, "lk2nd-msm8953.img")
        )
        res = ram_boot.run_ram_boot(
            image_path=self.img_path,
            manifest_path=sym_manifest_path,
            runner=mock_runner,
        )
        self.assertEqual(res["status"], pkg.STATUS_FAIL)
        self.assertEqual(res["reason"], pkg.FAIL_UNSAFE_IMAGE_PATH)
        self.assertFalse(res["executed"])
        mock_runner.assert_not_called()

    def test_wrong_serial_attached_returns_standby_no_device_with_zero_boot_calls(self) -> None:
        calls = []

        def fake_runner(argv, **_kwargs):
            calls.append(list(argv))
            if argv[1] == "devices":
                return subprocess.CompletedProcess(
                    argv, 0, stdout="other-device-999\tfastboot\n", stderr=""
                )
            raise AssertionError(f"fastboot boot should never be invoked: {argv}")

        with mock.patch("shutil.which", return_value="/usr/bin/fastboot"):
            res = ram_boot.run_ram_boot(
                image_path=self.img_path,
                expected_sha256=self.img_sha256,
                serial="29c95dba",
                runner=fake_runner,
            )

        self.assertEqual(res["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res["reason"], pkg.STANDBY_NO_DEVICE)
        self.assertFalse(res["executed"])
        self.assertEqual(calls, [["/usr/bin/fastboot", "devices"]])


class TestComposableStagesAndLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="mainline_stages_test_")
        self.runtime_root = os.path.join(self.tmpdir, "lab_runtime")
        self.env = {pkg.ENV_OPT_IN: "1", ENV_RUNTIME_ROOT: self.runtime_root}

        self.lk2nd_img = Path(self.tmpdir) / "lk2nd-msm8953.img"
        self.lk2nd_bytes = b"ANDROID!lk2nd-23.1-payload"
        self.lk2nd_img.write_bytes(self.lk2nd_bytes)
        self.lk2nd_sha = hashlib.sha256(self.lk2nd_bytes).hexdigest()

        self.mainline_img = Path(self.tmpdir) / "linux-7.3.0-boot.img"
        self.mainline_bytes = b"ANDROID!linux-7.3.0-tb-x704v-payload"
        self.mainline_img.write_bytes(self.mainline_bytes)
        self.mainline_sha = hashlib.sha256(self.mainline_bytes).hexdigest()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_validate_adb_argv_allows_readonly_and_rejects_destructive(self) -> None:
        for argv in (
            ["adb", "devices"],
            ["adb", "-s", "29c95dba", "shell", "uname", "-r"],
            ["adb", "-s", "29c95dba", "shell", "dmesg"],
            ["adb", "shell", "ps", "-A"],
            ["adb", "shell", "ls", "-la", "/dev/diag"],
            ["adb", "shell", "ss", "-tln"],
        ):
            ok, reason = stages.validate_adb_argv(argv)
            self.assertTrue(ok, msg=f"Expected allow for {argv}, got: {reason}")

        for argv in (
            ["adb", "reboot"],
            ["adb", "push", "foo", "/data/local/tmp/foo"],
            ["adb", "shell", "rm", "-rf", "/data/local/lab"],
            ["adb", "shell", "uname -r; reboot"],
            ["adb", "shell", "dd", "if=/dev/zero", "of=/dev/block/boot"],
            ["adb", "root"],
        ):
            ok, _ = stages.validate_adb_argv(argv)
            self.assertFalse(ok, msg=f"Expected rejection for {argv}")

    def test_stage1_lk2nd_banner_capture_via_fastboot_getvar(self) -> None:
        calls = []
        device_poll_count = {"n": 0}

        def fake_runner(argv, **_kwargs):
            calls.append(list(argv))
            if "devices" in argv:
                device_poll_count["n"] += 1
                # Initial discovery sees device; first post-boot poll is empty, second sees re-enumerated lk2nd
                if device_poll_count["n"] == 2:
                    return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
                return subprocess.CompletedProcess(argv, 0, stdout="29c95dba\tfastboot\n", stderr="")
            if "boot" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout="Booting... OKAY\n", stderr="")
            if "getvar" in argv:
                var = argv[-1]
                responses = {
                    "version-bootloader": "version-bootloader: lk2nd-23.1\nFinished. Total time: 0.002s\n",
                    "product": "product: lenovo-tb-x704v\nFinished. Total time: 0.001s\n",
                    "lk2nd": "lk2nd: 23.1\nFinished. Total time: 0.001s\n",
                    "version": "version: 0.5\nFinished. Total time: 0.001s\n",
                }
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr=responses.get(var, ""))
            raise AssertionError(f"Unexpected command: {argv}")

        with mock.patch("shutil.which", return_value="/usr/bin/fastboot"):
            res = probe.execute_probe(
                "ram-boot",
                env=self.env,
                image_path=str(self.lk2nd_img),
                expected_sha256=self.lk2nd_sha,
                serial="29c95dba",
                verify_banner=True,
                poll_attempts=3,
                poll_interval_s=0.0,
                runner=fake_runner,
                sleep_fn=lambda _s: None,
            )

        self.assertEqual(res["status"], pkg.STATUS_OK)
        self.assertEqual(res["reason"], "LK2ND_BANNER_VERIFIED")
        banner = res["ram_boot"]["lk2nd_banner"]
        self.assertTrue(banner["lk2nd_detected"])
        self.assertEqual(banner["banner_fields"]["version-bootloader"], "lk2nd-23.1")
        self.assertEqual(banner["banner_fields"]["product"], "lenovo-tb-x704v")
        self.assertTrue(any("getvar" in cmd for cmd in calls))

    def test_stage2_boot_mainline_captures_uname_and_scans_dmesg_without_fabrication(self) -> None:
        sample_dmesg = "\n".join(
            [
                "[    0.000000] Booting Linux on physical CPU 0x0000000000",
                "[    1.120000] spmi_pmic_arb: pm8953 regulator probe complete",
                "[    1.450000] Goodix-TS 3-005d: ID 911, version: 1060",
                "[    1.880000] [drm] Initialized msm 1.12.0 for 1a00000.display-subsystem",
                "[    2.310000] wcn36xx a204000.wifi: firmware WLAN version 'CNSS-PR-2-0'",
            ]
        )

        def fake_runner(argv, **_kwargs):
            bin_name = os.path.basename(argv[0])
            if bin_name == "fastboot":
                if "devices" in argv:
                    return subprocess.CompletedProcess(argv, 0, stdout="29c95dba\tfastboot\n", stderr="")
                if "boot" in argv:
                    return subprocess.CompletedProcess(argv, 0, stdout="Booting... OKAY\n", stderr="")
            if bin_name == "adb":
                if "devices" in argv:
                    return subprocess.CompletedProcess(
                        argv, 0, stdout="List of devices attached\n29c95dba\tdevice\n", stderr=""
                    )
                if argv[-2:] == ["uname", "-r"]:
                    return subprocess.CompletedProcess(argv, 0, stdout="7.3.0-msm8953-tb-x704v\n", stderr="")
                if argv[-1] == "dmesg":
                    return subprocess.CompletedProcess(argv, 0, stdout=sample_dmesg, stderr="")
            raise AssertionError(f"Unexpected command: {argv}")

        def fake_which(name):
            return {"fastboot": "/usr/bin/fastboot", "adb": "/usr/bin/adb"}.get(name)

        with mock.patch("shutil.which", side_effect=fake_which):
            res = probe.execute_probe(
                "boot-mainline",
                env=self.env,
                image_path=str(self.mainline_img),
                expected_sha256=self.mainline_sha,
                serial="29c95dba",
                poll_attempts=2,
                poll_interval_s=0.0,
                runner=fake_runner,
                sleep_fn=lambda _s: None,
            )

        self.assertEqual(res["status"], pkg.STATUS_OK)
        self.assertEqual(res["reason"], "MAINLINE_LOGS_CAPTURED")
        s2 = res["boot_mainline"]
        self.assertEqual(s2["uname_r"], "7.3.0-msm8953-tb-x704v")
        self.assertTrue(s2["is_mainline_7_3"])
        self.assertTrue(s2["dmesg_scan"]["all_signals_present"])
        self.assertEqual(
            set(s2["dmesg_scan"]["present_signals"]),
            {"pm8953", "goodix", "msm", "wcn36xx"},
        )

        # Partial dmesg must NOT fabricate missing signals
        partial = stages.scan_mainline_dmesg("[ 1.0] pm8953 ok\n[ 2.0] msm drm ok\n")
        self.assertFalse(partial["all_signals_present"])
        self.assertEqual(partial["present_signals"], ["pm8953", "msm"])
        self.assertEqual(partial["missing_signals"], ["goodix", "wcn36xx"])
        self.assertEqual(partial["signals"]["wcn36xx"]["match_count"], 0)
        self.assertEqual(partial["signals"]["wcn36xx"]["sample_lines"], [])

    def test_stage2_serial_console_capture_and_missing_transport_standby(self) -> None:
        def fake_fb_runner(argv, **_kwargs):
            if "devices" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout="29c95dba\tfastboot\n", stderr="")
            if "boot" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout="OKAY\n", stderr="")
            raise AssertionError(f"Unexpected command: {argv}")

        # Missing both adb binary and serial device -> STANDBY without fabricating logs
        def which_only_fastboot(name):
            return "/usr/bin/fastboot" if name == "fastboot" else None

        with mock.patch("shutil.which", side_effect=which_only_fastboot):
            res_standby = stages.run_boot_mainline(
                image_path=self.mainline_img,
                expected_sha256=self.mainline_sha,
                serial="29c95dba",
                transport="auto",
                runner=fake_fb_runner,
                sleep_fn=lambda _s: None,
            )
        self.assertEqual(res_standby["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_standby["reason"], pkg.STANDBY_TRANSPORT_MISSING)
        self.assertIsNone(res_standby["uname_r"])
        self.assertIsNone(res_standby["dmesg_scan"])

        # Missing serial device path in serial transport -> STANDBY_SERIAL_MISSING
        with mock.patch("shutil.which", side_effect=which_only_fastboot):
            res_no_ser = stages.run_boot_mainline(
                image_path=self.mainline_img,
                expected_sha256=self.mainline_sha,
                serial="29c95dba",
                transport="serial",
                serial_device="/dev/nonexistent_ttyUSB99",
                runner=fake_fb_runner,
                sleep_fn=lambda _s: None,
            )
        self.assertEqual(res_no_ser["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_no_ser["reason"], pkg.STANDBY_SERIAL_MISSING)
        self.assertIsNone(res_no_ser["dmesg_scan"])

        # Serial reader fallback succeeds when adb is missing
        serial_log = (
            "Linux version 7.3.0-msm8953 (gcc)\n"
            "[ 1.0] pm8953 ok\n"
            "[ 1.2] goodix ok\n"
            "[ 1.5] msm drm ok\n"
            "[ 2.0] wcn36xx ok\n"
        )
        with mock.patch("shutil.which", side_effect=which_only_fastboot):
            res_ser = stages.run_boot_mainline(
                image_path=self.mainline_img,
                expected_sha256=self.mainline_sha,
                serial="29c95dba",
                transport="auto",
                serial_device="/dev/ttyUSB0",
                runner=fake_fb_runner,
                serial_reader=lambda _dev, **_kw: serial_log,
                sleep_fn=lambda _s: None,
            )
        self.assertEqual(res_ser["status"], pkg.STATUS_OK)
        self.assertEqual(res_ser["transport"], "serial")
        self.assertEqual(res_ser["uname_r"], "7.3.0-msm8953")
        self.assertTrue(res_ser["dmesg_scan"]["all_signals_present"])

    def test_stage3_verify_rollback_healthy_unhealthy_and_missing_adb_standby(self) -> None:
        # Missing adb -> STANDBY_ADB_MISSING
        with mock.patch("shutil.which", return_value=None):
            res_missing = stages.run_verify_rollback(serial="29c95dba")
        self.assertEqual(res_missing["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_missing["reason"], pkg.STANDBY_ADB_MISSING)
        self.assertEqual(res_missing["checks"], {})

        # Healthy LineageOS 18.1 rollback
        def healthy_adb(argv, **_kwargs):
            if "devices" in argv:
                return subprocess.CompletedProcess(
                    argv, 0, stdout="List of devices attached\n29c95dba\tdevice\n", stderr=""
                )
            if argv[-2:] == ["uname", "-r"]:
                return subprocess.CompletedProcess(
                    argv, 0, stdout="3.18.140-lineageos-gf21bb40e154a\n", stderr=""
                )
            if argv[-2:] == ["ps", "-A"]:
                return subprocess.CompletedProcess(
                    argv, 0, stdout="root 1234 1 /system/bin/sh /data/local/deck/deck_watchdog.sh\n", stderr=""
                )
            if argv[-3:] == ["ls", "-la", "/dev/diag"]:
                return subprocess.CompletedProcess(
                    argv, 0, stdout="crw-rw---- 1 radio diag 240, 0 /dev/diag\n", stderr=""
                )
            if argv[-2:] == ["ss", "-tln"]:
                return subprocess.CompletedProcess(
                    argv, 0, stdout="LISTEN 0 128 0.0.0.0:8400 0.0.0.0:*\n", stderr=""
                )
            raise AssertionError(f"Unexpected adb command: {argv}")

        with mock.patch("shutil.which", return_value="/usr/bin/adb"):
            res_ok = stages.run_verify_rollback(serial="29c95dba", runner=healthy_adb)
        self.assertEqual(res_ok["status"], pkg.STATUS_OK)
        self.assertEqual(res_ok["reason"], "ROLLBACK_VERIFIED")
        self.assertTrue(res_ok["verified"])
        self.assertEqual(res_ok["failed_checks"], [])

        # Missing :8400 listener -> FAIL_ROLLBACK_UNHEALTHY
        def broken_port_adb(argv, **_kwargs):
            if argv[-2:] == ["ss", "-tln"]:
                return subprocess.CompletedProcess(argv, 0, stdout="LISTEN 0 128 127.0.0.1:5555\n", stderr="")
            return healthy_adb(argv, **_kwargs)

        with mock.patch("shutil.which", return_value="/usr/bin/adb"):
            res_fail = stages.run_verify_rollback(serial="29c95dba", runner=broken_port_adb)
        self.assertEqual(res_fail["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_fail["reason"], pkg.FAIL_ROLLBACK_UNHEALTHY)
        self.assertFalse(res_fail["verified"])
        self.assertEqual(res_fail["failed_checks"], ["port_8400"])

    def test_composable_ledger_persistence_and_status_step_readiness(self) -> None:
        runtime_dir = Path(self.runtime_root) / pkg.MODULE_NAME

        # 1. Record Stage 1 verified
        ledger.update_ledger_step(
            runtime_dir,
            1,
            name="lk2nd_ram_boot_banner",
            status="VERIFIED",
            ready=True,
            reason="LK2ND_BANNER_VERIFIED",
            evidence={"banner_fields": {"version-bootloader": "lk2nd-23.1"}},
        )
        # 2. Record Stage 2 failed first, then retried and verified -> Stage 1 must remain intact
        ledger.update_ledger_step(
            runtime_dir,
            2,
            name="mainline_linux_dmesg",
            status="FAIL",
            ready=False,
            reason="MAINLINE_LOGS_CAPTURED_PARTIAL",
            evidence={"missing_signals": ["wcn36xx"]},
        )
        ledger.update_ledger_step(
            runtime_dir,
            2,
            name="mainline_linux_dmesg",
            status="VERIFIED",
            ready=True,
            reason="MAINLINE_LOGS_CAPTURED",
            evidence={"uname_r": "7.3.0-msm8953"},
        )

        loaded = ledger.load_verification_ledger(runtime_dir)
        self.assertTrue(loaded["steps"]["1"]["ready"])
        self.assertEqual(
            loaded["steps"]["1"]["evidence"]["banner_fields"]["version-bootloader"],
            "lk2nd-23.1",
        )
        self.assertTrue(loaded["steps"]["2"]["ready"])

        # probe.py status surfaces per-step readiness for Steps 1 to 4
        with mock.patch("shutil.which", return_value=None):
            status_res = probe.execute_probe("status", env=self.env)
        readiness = status_res["verification_readiness"]
        self.assertEqual(readiness["ready_count"], 2)
        self.assertEqual(readiness["total_steps"], 4)
        self.assertFalse(readiness["all_steps_ready"])
        by_step = {s["step"]: s for s in readiness["steps"]}
        self.assertTrue(by_step["1"]["ready"])
        self.assertTrue(by_step["2"]["ready"])
        self.assertFalse(by_step["3"]["ready"])
        self.assertEqual(by_step["3"]["status"], "PENDING")
        self.assertFalse(by_step["4"]["ready"])

        # Complete Steps 3 and 4 and verify matrix + status report graduation_ready=True
        ledger.update_ledger_step(
            runtime_dir,
            3,
            name="cold_reboot_lineageos_recovery",
            status="VERIFIED",
            ready=True,
            reason="ROLLBACK_VERIFIED",
        )
        ledger.update_ledger_step(
            runtime_dir,
            4,
            name="lte_parity_report",
            status="VERIFIED",
            ready=True,
            reason=pkg.VERDICT_PASS_QMI_AND_DIAG_PARITY,
        )
        matrix_res = probe.execute_probe("matrix", env=self.env)
        m_ready = matrix_res["matrix"]["verification_readiness"]
        self.assertEqual(m_ready["ready_count"], 4)
        self.assertTrue(m_ready["all_steps_ready"])
        self.assertTrue(m_ready["graduation_ready"])

        # Verify opt-in gating and LabInstanceLock are still enforced on status
        no_opt = probe.execute_probe("status", env={ENV_RUNTIME_ROOT: self.runtime_root})
        self.assertEqual(no_opt["reason"], pkg.STANDBY_OPT_IN_REQUIRED)

        lock_path = runtime_dir / "mainline_probe.lock"
        holder = LabInstanceLock(lock_path)
        self.assertTrue(holder.try_acquire().acquired)
        try:
            contended = probe.execute_probe("status", env=self.env)
            self.assertEqual(contended["status"], pkg.STATUS_STANDBY)
            self.assertEqual(contended["reason"], pkg.STANDBY_LOCK_CONTENDED)
        finally:
            holder.release()


if __name__ == "__main__":
    unittest.main()
