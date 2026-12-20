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
    boot_verify,
    dtb_ingest,
    feasibility_matrix,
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


SAMPLE_FULL_DOWNSTREAM_DTS = """/dts-v1/;

/ {
    model = "Lenovo TB-X704V";
    compatible = "qcom,msm8953";

    soc {
        tlmm: pinctrl@1000000 {
            phandle = <0x3f>;
        };

        qcom,mdss_dsi_ctrl0@1a94000 {
            qcom,platform-reset-gpio = <0x3f 0x3d 0x0>;
            qcom,platform-bklight-en-gpio = <&tlmm 93 0>;
            qcom,platform-vsp-gpio = <&tlmm 94 0>;
            qcom,platform-vsn-gpio = <&tlmm 95 0>;
        };

        qcom,mdss_dsi_nt51021b_wuxga_video {
            qcom,mdss-dsi-panel-name = "nt51021b wuxga video mode dsi panel";
            qcom,mdss-dsi-panel-width = <0x780>;
            qcom,mdss-dsi-panel-height = <0x4b0>;
            qcom,mdss-dsi-h-front-porch = <80>;
            qcom,mdss-dsi-h-pulse-width = <0x20>;
            qcom,mdss-dsi-h-back-porch = <48>;
            qcom,mdss-dsi-v-front-porch = <10>;
            qcom,mdss-dsi-v-pulse-width = <4>;
            qcom,mdss-dsi-v-back-porch = <12>;
            qcom,mdss-dsi-panel-clockrate = <154000000>;
            qcom,mdss-dsi-panel-framerate = <60>;
            qcom,mdss-pan-physical-width-dimension = <217>;
            qcom,mdss-pan-physical-height-dimension = <136>;
            qcom,mdss-dsi-reset-sequence = <1 20 0 20 1 20>;
            qcom,mdss-dsi-on-command = [
                15 01 00 00 00 00 02 83 00
                05 01 00 00 78 00 02 11 00
                05 01 00 00 14 00 02 29 00
            ];
            qcom,mdss-dsi-off-command = [
                05 01 00 00 32 00 02 28 00
                05 01 00 00 78 00 02 10 00
            ];
        };
    };
};
"""

SAMPLE_PARTIAL_DOWNSTREAM_DTS = """/dts-v1/;

/ {
    soc {
        qcom,mdss_dsi_nt51021b_wuxga_video {
            qcom,mdss-dsi-panel-name = "nt51021b partial";
            qcom,mdss-dsi-panel-width = <1920>;
            qcom,mdss-dsi-panel-height = <1200>;
            qcom,mdss-dsi-h-front-porch = <80>;
            qcom,mdss-dsi-on-command = [ 05 01 00 00 78 00 02 11 00 ];
        };
    };
};
"""

SAMPLE_LK2ND_LOG_OK = """$ fastboot boot lk2nd-msm8953.img
Sending 'boot.img' (1024 KB)                       OKAY [  0.042s]
Booting                                            OKAY [  0.015s]
[120] welcome to lk2nd-23.1 (msm8953 / lenovo-tb-x704v)
[145] lk2nd: board=tb-x704v fastboot ready
"""

SAMPLE_DMESG_OK = """uname -r: 7.3.0-msm8953-barni2000
[    0.000000] Booting Linux on physical CPU 0x0000000000 [0x410fd034]
[    0.000000] Linux version 7.3.0-msm8953 (gcc 13.2.0) #1 SMP PREEMPT
[    1.102341] spmi-pmic-arb 200f000.spmi: pm8953 PMIC regulator rail probe complete
[    1.452100] Goodix-TS 3-005d: ID 911, version: 1060
[    2.018422] msm 1a00000.display-subsystem: [drm] bound 1a94000.dsi (panel-novatek-nt51021b)
[    2.781004] wcn36xx a204000.remoteproc:smd-edge:wcnss:wifi: firmware WLAN version 'CNSS-PR-2-0-1-2'
"""

SAMPLE_RECOVERY_OK = {
    "lineageos_version": "18.1",
    "kernel_release": "3.18.140-lineageos-gf21bb40e154a",
    "deck_watchdog.sh": "running",
    "/dev/diag": True,
    ":8400": {"http_status": 200, "healthy": True},
    "manual_recovery_required": False,
}

SAMPLE_QMI_OBS_FULL = {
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


class TestDtbIngest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="mainline_dtb_ingest_test_")
        self.runtime_root = os.path.join(self.tmpdir, "lab_runtime")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_valid_full_dts_dump_extracts_timings_dcs_gpios_and_provenance(self) -> None:
        dts_file = Path(self.tmpdir) / "tb_x704v_downstream.dts"
        dts_file.write_text(SAMPLE_FULL_DOWNSTREAM_DTS, encoding="utf-8")
        expected_sha = hashlib.sha256(dts_file.read_bytes()).hexdigest()
        out_manifest = Path(self.tmpdir) / "updated_manifest.json"

        res = dtb_ingest.ingest_downstream_dts(dts_file, output_path=out_manifest)
        self.assertEqual(res["status"], pkg.STATUS_OK)
        self.assertTrue(res["complete"])
        self.assertEqual(res["verification_status"], "VERIFIED_FROM_DOWNSTREAM_DTB")
        self.assertEqual(res["unverified_fields"], [])

        prov = res["extraction_provenance"]
        self.assertEqual(prov["source_sha256"], expected_sha)
        self.assertEqual(prov["source_size_bytes"], dts_file.stat().st_size)
        self.assertIn("/soc/qcom,mdss_dsi_nt51021b_wuxga_video", prov["matched_nodes"])

        timings = res["updated_manifest"]["timings"]
        self.assertTrue(timings["verified"])
        self.assertEqual(timings["hactive"], 1920)
        self.assertEqual(timings["vactive"], 1200)
        self.assertEqual(timings["hfront_porch"], 80)
        self.assertEqual(timings["hsync_len"], 32)
        self.assertEqual(timings["hback_porch"], 48)
        self.assertEqual(timings["vfront_porch"], 10)
        self.assertEqual(timings["vsync_len"], 4)
        self.assertEqual(timings["vback_porch"], 12)
        self.assertEqual(timings["clock_khz"], 154000)
        self.assertEqual(timings["refresh_hz"], 60)

        init_seq = res["updated_manifest"]["init_sequence_placeholders"]
        self.assertTrue(init_seq["verified"])
        self.assertEqual(len(init_seq["on_commands"]), 3)
        self.assertEqual(init_seq["on_commands"][0]["dtype"], "0x15")
        self.assertEqual(init_seq["on_commands"][1]["wait_ms"], 120)
        self.assertEqual(len(init_seq["off_commands"]), 2)
        self.assertEqual(init_seq["reset_sequence"], [1, 20, 0, 20, 1, 20])

        gpios = res["updated_manifest"]["gpios"]
        self.assertTrue(gpios["reset"]["verified"])
        self.assertEqual(gpios["reset"]["controller"], "tlmm")
        self.assertEqual(gpios["reset"]["pin"], 61)
        self.assertEqual(gpios["backlight_enable"]["pin"], 93)
        self.assertEqual(gpios["vsp_enable"]["pin"], 94)
        self.assertEqual(gpios["vsn_enable"]["pin"], 95)

        self.assertTrue(out_manifest.is_file())
        written = json.loads(out_manifest.read_text(encoding="utf-8"))
        self.assertEqual(written["extraction_provenance"]["source_sha256"], expected_sha)

    def test_partial_dts_dump_leaves_missing_properties_unverified(self) -> None:
        dts_file = Path(self.tmpdir) / "partial.dts"
        dts_file.write_text(SAMPLE_PARTIAL_DOWNSTREAM_DTS, encoding="utf-8")

        res = dtb_ingest.ingest_downstream_dts(dts_file)
        self.assertEqual(res["status"], pkg.STATUS_OK)
        self.assertFalse(res["complete"])
        self.assertIn("UNVERIFIED", res["verification_status"])

        timings = res["updated_manifest"]["timings"]
        self.assertFalse(timings["verified"])
        self.assertEqual(timings["hfront_porch"], 80)
        self.assertIsNone(timings["hsync_len"])
        self.assertIsNone(timings["clock_khz"])
        self.assertIn("timings.hsync_len", res["unverified_fields"])
        self.assertIn("init_sequence.off_commands", res["unverified_fields"])
        self.assertIn("gpios.reset", res["unverified_fields"])

        init_seq = res["updated_manifest"]["init_sequence_placeholders"]
        self.assertFalse(init_seq["verified"])
        self.assertEqual(len(init_seq["on_commands"]), 1)
        self.assertEqual(init_seq["off_commands"], [])

    def test_missing_or_symlinked_or_non_mdss_dts_handled_cleanly(self) -> None:
        res_none = dtb_ingest.ingest_downstream_dts(None)
        self.assertEqual(res_none["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_none["reason"], pkg.STANDBY_DTS_DUMP_MISSING)

        dts_file = Path(self.tmpdir) / "empty.dts"
        dts_file.write_text("/dts-v1/; / { model = \"other\"; };\n", encoding="utf-8")
        res_no_mdss = dtb_ingest.ingest_downstream_dts(dts_file)
        self.assertEqual(res_no_mdss["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_no_mdss["reason"], pkg.FAIL_DTS_INGEST)

        sym = Path(self.tmpdir) / "sym.dts"
        os.symlink(dts_file, sym)
        res_sym = dtb_ingest.ingest_downstream_dts(sym)
        self.assertEqual(res_sym["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_sym["reason"], pkg.FAIL_UNSAFE_INPUT_PATH)

    def test_cli_ingest_dtb_writes_jsonl_event(self) -> None:
        dts_file = Path(self.tmpdir) / "tb_x704v.dts"
        dts_file.write_text(SAMPLE_FULL_DOWNSTREAM_DTS, encoding="utf-8")
        env = {pkg.ENV_OPT_IN: "1", ENV_RUNTIME_ROOT: self.runtime_root}
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = probe.main(["ingest-dtb", "--dts-dump", str(dts_file)], env=env)
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["action"], "ingest-dtb")
        self.assertEqual(payload["status"], pkg.STATUS_OK)
        self.assertTrue(payload["complete"])

        log_file = Path(self.runtime_root) / pkg.MODULE_NAME / "mainline_probe.jsonl"
        entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["action"], "ingest-dtb")
        self.assertTrue(entries[0]["complete"])
        self.assertEqual(len(entries[0]["source_sha256"]), 64)


class TestBootAndGraduationVerifiers(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="mainline_boot_verify_test_")
        self.runtime_root = os.path.join(self.tmpdir, "lab_runtime")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_lk2nd_banner_pass_fail_and_forbidden_flash_rejection(self) -> None:
        res_ok = boot_verify.verify_lk2nd_banner(SAMPLE_LK2ND_LOG_OK)
        self.assertEqual(res_ok["status"], pkg.STATUS_OK)
        self.assertTrue(res_ok["passed"])
        self.assertTrue(res_ok["zero_flash_commands"])
        self.assertEqual(res_ok["version"], "23.1")

        bad_flash_log = SAMPLE_LK2ND_LOG_OK + "\n$ fastboot flash boot lk2nd-msm8953.img\n"
        res_flash = boot_verify.verify_lk2nd_banner(bad_flash_log)
        self.assertEqual(res_flash["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_flash["reason"], pkg.FAIL_FORBIDDEN_FLASH_DETECTED)
        self.assertFalse(res_flash["zero_flash_commands"])
        self.assertGreaterEqual(len(res_flash["flash_violations"]), 1)

        res_incomplete = boot_verify.verify_lk2nd_banner("fastboot boot ok\n")
        self.assertEqual(res_incomplete["status"], pkg.STATUS_FAIL)
        self.assertIn("lk2nd_banner_token", res_incomplete["missing_signals"])

        res_standby = boot_verify.verify_lk2nd_banner(None)
        self.assertEqual(res_standby["status"], pkg.STATUS_STANDBY)

    def test_mainline_dmesg_pass_old_kernel_and_missing_drivers(self) -> None:
        res_ok = boot_verify.verify_mainline_dmesg(SAMPLE_DMESG_OK)
        self.assertEqual(res_ok["status"], pkg.STATUS_OK)
        self.assertTrue(res_ok["passed"])
        self.assertTrue(res_ok["kernel_version_ok"])
        self.assertEqual(res_ok["drivers_missing"], [])

        # 6.19+ is also accepted
        dmesg_619 = SAMPLE_DMESG_OK.replace("7.3.0-msm8953", "6.19.2-msm8953")
        res_619 = boot_verify.verify_mainline_dmesg(dmesg_619)
        self.assertEqual(res_619["status"], pkg.STATUS_OK)

        # Downstream 3.18.140 must fail
        dmesg_old = SAMPLE_DMESG_OK.replace("7.3.0-msm8953", "3.18.140-lineageos")
        res_old = boot_verify.verify_mainline_dmesg(dmesg_old)
        self.assertEqual(res_old["status"], pkg.STATUS_FAIL)
        self.assertFalse(res_old["kernel_version_ok"])

        # Missing wcn36xx and goodix lines must fail
        dmesg_missing = "\n".join(
            ln for ln in SAMPLE_DMESG_OK.splitlines()
            if "wcn36xx" not in ln and "Goodix" not in ln
        )
        res_missing = boot_verify.verify_mainline_dmesg(dmesg_missing)
        self.assertEqual(res_missing["status"], pkg.STATUS_FAIL)
        self.assertIn("wcn36xx", res_missing["drivers_missing"])
        self.assertIn("goodix", res_missing["drivers_missing"])

        # Driver probe failure with no ok line must fail
        dmesg_err = SAMPLE_DMESG_OK.replace(
            "wcn36xx a204000.remoteproc:smd-edge:wcnss:wifi: firmware WLAN version 'CNSS-PR-2-0-1-2'",
            "wcn36xx: probe of a204000.remoteproc:smd-edge:wcnss:wifi failed with error -2",
        )
        res_err = boot_verify.verify_mainline_dmesg(dmesg_err)
        self.assertEqual(res_err["status"], pkg.STATUS_FAIL)
        self.assertIn("wcn36xx", res_err["drivers_missing"])
        self.assertIn("wcn36xx", res_err["driver_probe_errors"])

    def test_cold_reboot_recovery_pass_and_failures(self) -> None:
        res_ok = boot_verify.verify_cold_reboot_recovery(SAMPLE_RECOVERY_OK)
        self.assertEqual(res_ok["status"], pkg.STATUS_OK)
        self.assertTrue(res_ok["passed"])
        self.assertEqual(res_ok["checks_failed"], [])

        bad_snapshot = dict(SAMPLE_RECOVERY_OK)
        bad_snapshot["/dev/diag"] = False
        bad_snapshot[":8400"] = "down"
        res_bad = boot_verify.verify_cold_reboot_recovery(bad_snapshot)
        self.assertEqual(res_bad["status"], pkg.STATUS_FAIL)
        self.assertIn("/dev/diag", res_bad["checks_failed"])
        self.assertIn(":8400", res_bad["checks_failed"])

        manual_snapshot = dict(SAMPLE_RECOVERY_OK)
        manual_snapshot["manual_recovery_required"] = True
        res_manual = boot_verify.verify_cold_reboot_recovery(manual_snapshot)
        self.assertEqual(res_manual["status"], pkg.STATUS_FAIL)
        self.assertIn("zero_manual_recovery", res_manual["checks_failed"])

    def test_combined_graduation_gates_standby_partial_fail_and_ready(self) -> None:
        # No files -> STANDBY with all 4 missing gates
        res_empty = boot_verify.evaluate_graduation_gates(
            endpoint_scan={"qmi_endpoints": [], "diag_present": False, "diag_path": "/dev/diag"}
        )
        self.assertEqual(res_empty["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_empty["reason"], pkg.STANDBY_GATES_INCOMPLETE)
        self.assertFalse(res_empty["graduation_ready"])
        self.assertEqual(
            res_empty["missing_gates"],
            [
                "lk2nd_ram_boot_banner",
                "mainline_linux_dmesg",
                "cold_reboot_lineageos_recovery",
                "lte_parity_report",
            ],
        )

        lk_path = Path(self.tmpdir) / "lk2nd.log"
        dm_path = Path(self.tmpdir) / "dmesg.log"
        rec_path = Path(self.tmpdir) / "recovery.json"
        qmi_path = Path(self.tmpdir) / "qmi.json"

        lk_path.write_text(SAMPLE_LK2ND_LOG_OK, encoding="utf-8")
        dm_path.write_text(SAMPLE_DMESG_OK, encoding="utf-8")
        rec_path.write_text(json.dumps(SAMPLE_RECOVERY_OK), encoding="utf-8")
        qmi_path.write_text(json.dumps(SAMPLE_QMI_OBS_FULL), encoding="utf-8")

        # All 4 pass -> OK, graduation_ready=True
        res_all = boot_verify.evaluate_graduation_gates(
            lk2nd_log_path=lk_path,
            dmesg_log_path=dm_path,
            recovery_json_path=rec_path,
            qmi_observation_path=qmi_path,
            endpoint_scan={"qmi_endpoints": [], "diag_present": False, "diag_path": "/dev/diag"},
        )
        self.assertEqual(res_all["status"], pkg.STATUS_OK)
        self.assertTrue(res_all["graduation_ready"])
        self.assertEqual(len(res_all["passed_gates"]), 4)
        self.assertEqual(res_all["missing_gates"], [])
        self.assertEqual(res_all["failed_gates"], [])

        # Partial (2 pass, 2 missing) -> STANDBY
        res_partial = boot_verify.evaluate_graduation_gates(
            lk2nd_log_path=lk_path,
            dmesg_log_path=dm_path,
            endpoint_scan={"qmi_endpoints": [], "diag_present": False, "diag_path": "/dev/diag"},
        )
        self.assertEqual(res_partial["status"], pkg.STATUS_STANDBY)
        self.assertFalse(res_partial["graduation_ready"])
        self.assertEqual(
            res_partial["missing_gates"],
            ["cold_reboot_lineageos_recovery", "lte_parity_report"],
        )

        # CLI verify-boot with no files -> STANDBY with missing_gates + JSONL log
        env = {pkg.ENV_OPT_IN: "1", ENV_RUNTIME_ROOT: self.runtime_root}
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = probe.main(["verify-boot"], env=env)
        self.assertEqual(rc, 0)
        cli_empty = json.loads(buf.getvalue())
        self.assertEqual(cli_empty["status"], pkg.STATUS_STANDBY)
        self.assertEqual(len(cli_empty["missing_gates"]), 4)

        # CLI verify-boot with all 4 files -> OK + JSONL log
        buf_ok = io.StringIO()
        with redirect_stdout(buf_ok):
            rc_ok = probe.main(
                [
                    "verify-boot",
                    "--lk2nd-log",
                    str(lk_path),
                    "--dmesg-log",
                    str(dm_path),
                    "--recovery-json",
                    str(rec_path),
                    "--qmi-observation",
                    str(qmi_path),
                ],
                env=env,
            )
        self.assertEqual(rc_ok, 0)
        cli_ok = json.loads(buf_ok.getvalue())
        self.assertEqual(cli_ok["status"], pkg.STATUS_OK)
        self.assertTrue(cli_ok["graduation_ready"])

        log_file = Path(self.runtime_root) / pkg.MODULE_NAME / "mainline_probe.jsonl"
        entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["action"], "verify-boot")
        self.assertFalse(entries[0]["graduation_ready"])
        self.assertEqual(entries[1]["action"], "verify-boot")
        self.assertTrue(entries[1]["graduation_ready"])


if __name__ == "__main__":
    unittest.main()
