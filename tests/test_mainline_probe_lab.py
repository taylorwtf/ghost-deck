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
    dtb_extractor,
    feasibility_matrix,
    firmware_staging,
    lte_parity_gate,
    probe,
    ram_boot,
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


class TestSemanticDtsValidationAndManifestLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="mainline_semantic_test_")
        self.base_dts = pkg.DTS_DRAFT_PATH.read_text(encoding="utf-8")
        self.base_manifest = json.loads(pkg.PANEL_MANIFEST_PATH.read_text(encoding="utf-8"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_dts(self, name: str, content: str) -> Path:
        p = Path(self.tmpdir) / name
        p.write_text(content, encoding="utf-8")
        return p

    def _write_manifest(self, name: str, data: dict) -> Path:
        p = Path(self.tmpdir) / name
        p.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return p

    def test_repo_dts_resolves_all_phandles_and_required_subsystems(self) -> None:
        res = artifacts.validate_dts_draft()
        self.assertTrue(res["valid"], msg=f"Unexpected errors: {res['errors']}")
        self.assertEqual(res["metrics"]["unresolved_phandles"], [])
        for label in ("gpu_mem", "mpss_mem", "wcnss_mem", "usb_id"):
            self.assertIn(label, res["metrics"]["defined_labels"])
        for override in ("mpss", "sdhc_2", "usb3", "usb_hs_phy", "pmi8950_lab", "pmi8950_ibb", "pmi8950_wled"):
            self.assertIn(override, res["metrics"]["node_overrides"])

    def test_dts_validator_rejects_omitted_gpu_mem(self) -> None:
        broken = self.base_dts.replace(
            "\t\tgpu_mem: gpu@8f600000 {\n\t\t\tno-map;\n\t\t\treg = <0x0 0x8f600000 0x0 0x00200000>;\n\t\t};\n",
            "",
        )
        res = artifacts.validate_dts_draft(self._write_dts("no_gpu_mem.dts", broken), run_dtc=False)
        self.assertFalse(res["valid"])
        joined = " ".join(res["errors"])
        self.assertIn("gpu_mem", joined)
        self.assertIn("gpu_mem", res["metrics"]["unresolved_phandles"])

    def test_dts_validator_rejects_omitted_mpss(self) -> None:
        broken = self.base_dts.replace(
            "&mpss {\n"
            "\tstatus = \"okay\";\n"
            "\tmemory-region = <&mpss_mem>;\n"
            "\tfirmware-name = \"qcom/msm8953/mba.mbn\", \"qcom/msm8953/modem.mbn\"; /* UNVERIFIED: stage squashed modem PIL outside Git */\n"
            "};\n",
            "",
        )
        res = artifacts.validate_dts_draft(self._write_dts("no_mpss.dts", broken), run_dtc=False)
        self.assertFalse(res["valid"])
        self.assertTrue(any("&mpss" in e for e in res["errors"]))

    def test_dts_validator_rejects_missing_panel_backlight(self) -> None:
        broken = self.base_dts.replace("\t\tbacklight = <&pmi8950_wled>;\n", "")
        res = artifacts.validate_dts_draft(self._write_dts("no_backlight.dts", broken), run_dtc=False)
        self.assertFalse(res["valid"])
        self.assertTrue(any("backlight" in e for e in res["errors"]))

    def test_dts_validator_rejects_missing_usb_hs_phy_and_extcon(self) -> None:
        broken = self.base_dts.replace(
            "\textcon = <&usb_id>; /* UNVERIFIED: confirm extcon phandle on TB-X704V */\n",
            "",
        ).replace(
            "&usb_hs_phy {\n"
            "\tstatus = \"okay\";\n"
            "\tvdd-supply = <&pm8953_l3>; /* UNVERIFIED: confirm USB HS PHY 0.925V rail */\n"
            "\tvdda-pll-supply = <&pm8953_l7>; /* UNVERIFIED: confirm USB HS PHY 1.8V PLL rail */\n"
            "\tvdda-phy-dpdm-supply = <&pm8953_l13>; /* UNVERIFIED: confirm USB HS PHY 3.075V DPDM rail */\n"
            "};\n",
            "",
        )
        res = artifacts.validate_dts_draft(self._write_dts("no_usb_phy.dts", broken), run_dtc=False)
        self.assertFalse(res["valid"])
        joined = " ".join(res["errors"])
        self.assertIn("extcon", joined)
        self.assertIn("&usb_hs_phy", joined)

    def test_dts_validator_rejects_dangling_sdhc2_alias(self) -> None:
        broken = self.base_dts.replace(
            "&sdhc_2 {\n"
            "\tstatus = \"okay\";\n"
            "\tvmmc-supply = <&pm8953_l11>; /* UNVERIFIED: confirm microSD vmmc rail */\n"
            "\tvqmmc-supply = <&pm8953_l12>; /* UNVERIFIED: confirm microSD vqmmc rail */\n"
            "\tcd-gpios = <&tlmm 133 GPIO_ACTIVE_LOW>; /* UNVERIFIED: placeholder CD GPIO */\n"
            "\tpinctrl-0 = <&sdc2_cd_default>;\n"
            "\tpinctrl-names = \"default\";\n"
            "};\n",
            "",
        )
        res = artifacts.validate_dts_draft(self._write_dts("no_sdhc2.dts", broken), run_dtc=False)
        self.assertFalse(res["valid"])
        self.assertIn("sdhc_2", res["metrics"]["unresolved_phandles"])
        self.assertTrue(any("&sdhc_2" in e for e in res["errors"]))

    def test_dts_validator_rejects_positive_fixed_regulator_for_vsn(self) -> None:
        pos_vsn = (
            "\treg_lcd_vsn: regulator-lcd-vsn {\n"
            "\t\tcompatible = \"regulator-fixed\";\n"
            "\t\tregulator-name = \"lcd_vsn\";\n"
            "\t\tregulator-min-microvolt = <5500000>;\n"
            "\t\tregulator-max-microvolt = <5500000>;\n"
            "\t};\n"
            "};\n"
        )
        broken = self.base_dts.replace(
            "\t\tpinctrl-names = \"default\";\n\t};\n};\n",
            "\t\tpinctrl-names = \"default\";\n\t};\n" + pos_vsn,
        ).replace(
            "vsn-supply = <&pmi8950_ibb>;",
            "vsn-supply = <&reg_lcd_vsn>;",
        )
        res = artifacts.validate_dts_draft(self._write_dts("pos_vsn.dts", broken), run_dtc=False)
        self.assertFalse(res["valid"])
        self.assertTrue(any("regulator-fixed" in e and "negative-rail" in e for e in res["errors"]))

    def test_dts_validator_optional_dtc_warnings_without_failing(self) -> None:
        def fake_dtc(argv, **_kwargs):
            return subprocess.CompletedProcess(
                argv, 1, stdout="", stderr="Warning (unit_address_vs_reg): test warning\n"
            )

        with mock.patch("shutil.which", return_value="/usr/bin/dtc"):
            res = artifacts.validate_dts_draft(runner=fake_dtc)
        self.assertTrue(res["valid"])
        self.assertTrue(res["metrics"]["dtc_checked"])
        self.assertTrue(any("unit_address_vs_reg" in w for w in res["warnings"]))

        with mock.patch("shutil.which", return_value=None):
            res_no_dtc = artifacts.validate_dts_draft()
        self.assertTrue(res_no_dtc["valid"])
        self.assertFalse(res_no_dtc["metrics"]["dtc_checked"])

    def test_panel_manifest_verified_lifecycle_passes_and_validates_fields(self) -> None:
        verified = json.loads(json.dumps(self.base_manifest))
        verified["panel"]["verification_status"] = "VERIFIED_FROM_DOWNSTREAM_DTB"
        verified["timings"].update(
            {
                "hfront_porch": 80,
                "hsync_len": 20,
                "hback_porch": 60,
                "vfront_porch": 12,
                "vsync_len": 4,
                "vback_porch": 10,
                "clock_khz": 153840,
                "verified": True,
            }
        )
        verified["init_sequence_placeholders"].update(
            {
                "on_commands": [{"type": "0x05", "wait_ms": 120, "payload": ["0x11"]}],
                "off_commands": [{"type": "0x05", "wait_ms": 20, "payload": ["0x28"]}],
                "verified": True,
            }
        )
        verified["provenance"] = {
            "source_dtb_sha256": "a" * 64,
            "extracted_at": "2026-12-20T20:00:00Z",
        }

        res_ok = artifacts.validate_panel_manifest(self._write_manifest("verified.json", verified))
        self.assertTrue(res_ok["valid"], msg=f"Errors: {res_ok['errors']}")
        self.assertEqual(res_ok["metrics"]["lifecycle_state"], "VERIFIED")

        # Missing provenance must fail in VERIFIED mode
        no_prov = json.loads(json.dumps(verified))
        del no_prov["provenance"]
        res_no_prov = artifacts.validate_panel_manifest(self._write_manifest("no_prov.json", no_prov))
        self.assertFalse(res_no_prov["valid"])
        self.assertTrue(any("provenance" in e for e in res_no_prov["errors"]))

        # Null porch in VERIFIED mode must fail
        null_porch = json.loads(json.dumps(verified))
        null_porch["timings"]["hfront_porch"] = None
        res_null = artifacts.validate_panel_manifest(self._write_manifest("null_porch.json", null_porch))
        self.assertFalse(res_null["valid"])
        self.assertTrue(any("hfront_porch" in e for e in res_null["errors"]))

        # Non-null porch in UNVERIFIED mode must fail ZERO-MOCK
        unver_porch = json.loads(json.dumps(self.base_manifest))
        unver_porch["timings"]["hfront_porch"] = 80
        res_unver = artifacts.validate_panel_manifest(self._write_manifest("unver_porch.json", unver_porch))
        self.assertFalse(res_unver["valid"])
        self.assertTrue(any("ZERO-MOCK" in e for e in res_unver["errors"]))


class TestDownstreamDtbExtractorAndFirmwareStaging(unittest.TestCase):
    SYNTHETIC_DOWNSTREAM_DTS = """/dts-v1/;
/ {
	reserved-memory {
		gpu_region@8f600000 {
			reg = <0x0 0x8f600000 0x0 0x00200000>;
		};
		modem_region@86800000 {
			reg = <0x0 0x86800000 0x0 0x06600000>;
		};
		wcnss_region@8f800000 {
			reg = <0x0 0x8f800000 0x0 0x00700000>;
		};
	};

	soc {
		qcom,mdss_dsi_nt51021b_wuxga_video {
			qcom,mdss-dsi-panel-width = <1920>;
			qcom,mdss-dsi-panel-height = <1200>;
			qcom,mdss-dsi-h-front-porch = <80>;
			qcom,mdss-dsi-h-pulse-width = <20>;
			qcom,mdss-dsi-h-back-porch = <60>;
			qcom,mdss-dsi-v-front-porch = <12>;
			qcom,mdss-dsi-v-pulse-width = <4>;
			qcom,mdss-dsi-v-back-porch = <10>;
			qcom,mdss-dsi-panel-framerate = <60>;
			qcom,mdss-dsi-panel-clockrate = <153840000>;
			qcom,mdss-pan-physical-width-dimension = <217>;
			qcom,mdss-pan-physical-height-dimension = <136>;
			qcom,mdss-dsi-bpp = <24>;
			qcom,mdss-dsi-panel-type = "dsi_video_mode";
			qcom,mdss-dsi-traffic-mode = "burst_mode";
			qcom,mdss-dsi-h-sync-pulse = <1>;
			qcom,mdss-dsi-eot-packet-disabled;
			qcom,mdss-dsi-lane-0-state;
			qcom,mdss-dsi-lane-1-state;
			qcom,mdss-dsi-lane-2-state;
			qcom,mdss-dsi-lane-3-state;
			qcom,mdss-dsi-reset-sequence = <1 10>, <0 10>, <1 20>;
			qcom,mdss-dsi-on-command = [
				05 01 00 00 78 00 02 11 00
				05 01 00 00 14 00 02 29 00
			];
			qcom,mdss-dsi-off-command = [
				05 01 00 00 14 00 02 28 00
				05 01 00 00 78 00 02 10 00
			];
			qcom,platform-reset-gpio = <&tlmm 61 0>;
		};
	};
};
"""

    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="mainline_extract_test_")
        self.runtime_root = os.path.join(self.tmpdir, "lab_runtime")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_extract_subcommand_populates_verified_manifest_and_gap_report(self) -> None:
        src_dts = Path(self.tmpdir) / "tb_x704v_downstream.dts"
        src_dts.write_text(self.SYNTHETIC_DOWNSTREAM_DTS, encoding="utf-8")
        out_manifest = Path(self.tmpdir) / "nt51021b_verified.json"

        # Without opt-in -> STANDBY and zero side effects
        env_no_opt = {ENV_RUNTIME_ROOT: self.runtime_root}
        buf_standby = io.StringIO()
        with redirect_stdout(buf_standby):
            rc = probe.main(
                ["extract", "--input", str(src_dts), "--output", str(out_manifest)],
                env=env_no_opt,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf_standby.getvalue())["status"], pkg.STATUS_STANDBY)
        self.assertFalse(out_manifest.exists())

        # With opt-in -> extracts and passes VERIFIED manifest validation
        env_opt = {pkg.ENV_OPT_IN: "1", ENV_RUNTIME_ROOT: self.runtime_root}
        buf_ok = io.StringIO()
        with redirect_stdout(buf_ok):
            rc_ok = probe.main(
                ["extract", "--input", str(src_dts), "--output", str(out_manifest)],
                env=env_opt,
            )
        self.assertEqual(rc_ok, 0)
        payload = json.loads(buf_ok.getvalue())
        self.assertEqual(payload["status"], pkg.STATUS_OK)
        ext = payload["extraction"]
        self.assertTrue(out_manifest.is_file())
        self.assertTrue(ext["manifest_validation"]["valid"])
        self.assertEqual(ext["manifest_validation"]["metrics"]["lifecycle_state"], "VERIFIED")
        self.assertEqual(ext["manifest"]["timings"]["hfront_porch"], 80)
        self.assertEqual(ext["manifest"]["timings"]["clock_khz"], 153840)
        self.assertEqual(len(ext["manifest"]["init_sequence_placeholders"]["on_commands"]), 2)
        self.assertEqual(len(ext["manifest"]["init_sequence_placeholders"]["off_commands"]), 2)
        self.assertEqual(len(ext["manifest"]["init_sequence_placeholders"]["reset_sequence"]), 3)
        self.assertEqual(
            ext["manifest"]["provenance"]["source_dtb_sha256"],
            hashlib.sha256(src_dts.read_bytes()).hexdigest(),
        )
        gap = ext["dts_gap_report"]
        self.assertGreater(gap["total_unverified_markers"], 10)
        self.assertGreater(gap["matched_candidates_count"], 0)

    def test_extract_dtb_uses_dtc_or_returns_standby_when_missing(self) -> None:
        fake_dtb = Path(self.tmpdir) / "downstream.dtb"
        fake_dtb.write_bytes(b"\xd0\x0d\xfe\xedfake-dtb")

        with mock.patch("shutil.which", return_value=None):
            res_standby = dtb_extractor.extract_from_downstream_dts(fake_dtb)
        self.assertEqual(res_standby["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_standby["reason"], pkg.STANDBY_DTC_MISSING)

        def fake_dtc(argv, **_kwargs):
            return subprocess.CompletedProcess(argv, 0, stdout=self.SYNTHETIC_DOWNSTREAM_DTS, stderr="")

        with mock.patch("shutil.which", return_value="/usr/bin/dtc"):
            res_ok = dtb_extractor.extract_from_downstream_dts(fake_dtb, runner=fake_dtc)
        self.assertEqual(res_ok["status"], pkg.STATUS_OK)
        self.assertEqual(res_ok["manifest"]["panel"]["verification_status"], "VERIFIED_FROM_DOWNSTREAM_DTB")

    def test_firmware_staging_helper_checks_split_and_squashed_outside_git(self) -> None:
        # Must reject staging paths inside deck/lab/mainline_probe/
        res_unsafe = firmware_staging.check_a506_zap_staging(split_dir=pkg.PACKAGE_DIR)
        self.assertEqual(res_unsafe["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_unsafe["reason"], pkg.FAIL_UNSAFE_STAGING_PATH)

        # Split segments present, squashed missing -> STANDBY_SQUASH_REQUIRED + pil-squasher command
        split_dir = Path(self.tmpdir) / "pil_split"
        split_dir.mkdir()
        for seg in firmware_staging.A506_ZAP_SPLIT_SEGMENTS:
            (split_dir / seg).write_bytes(b"ELF-PIL-" + seg.encode("ascii"))

        squashed_dir = Path(self.tmpdir) / "linux_fw"
        res_split = firmware_staging.check_a506_zap_staging(
            split_dir=split_dir,
            squashed_dir=squashed_dir,
        )
        self.assertEqual(res_split["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_split["reason"], pkg.STANDBY_SQUASH_REQUIRED)
        self.assertTrue(res_split["split"]["all_present"])
        self.assertIn("pil-squasher", res_split["pil_squasher_command"])
        self.assertIn("qcom/msm8953/a506_zap.mbn", res_split["pil_squasher_command"])

        # Squashed .mbn present -> STATUS_OK
        mbn_path = squashed_dir / "qcom" / "msm8953" / "a506_zap.mbn"
        mbn_path.parent.mkdir(parents=True)
        mbn_path.write_bytes(b"SQUASHED-A506-ZAP-MBN")

        env_opt = {pkg.ENV_OPT_IN: "1", ENV_RUNTIME_ROOT: self.runtime_root}
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = probe.main(
                ["firmware-check", "--split-dir", str(split_dir), "--squashed-dir", str(squashed_dir)],
                env=env_opt,
            )
        self.assertEqual(rc, 0)
        fw_payload = json.loads(buf.getvalue())
        self.assertEqual(fw_payload["status"], pkg.STATUS_OK)
        self.assertEqual(fw_payload["reason"], "SQUASHED_FIRMWARE_READY")
        self.assertTrue(fw_payload["firmware"]["squashed"]["ready"])


if __name__ == "__main__":
    unittest.main()
