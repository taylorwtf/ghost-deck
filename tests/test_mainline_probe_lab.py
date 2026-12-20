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
    collectors,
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


class TestQrtrEndpointScanAndDtsModemNodes(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="mainline_qrtr_test_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_scan_local_lte_endpoints_detects_rpmsg_ipcrtr_and_af_qipcrtr(self) -> None:
        rpmsg_dir = Path(self.tmpdir) / "rpmsg"
        rpmsg_dir.mkdir()
        ipcrtr_dev = rpmsg_dir / "4080000.remoteproc:glink-edge.IPCRTR.-1.-1"
        ipcrtr_dev.touch()
        qmi_dev = Path(self.tmpdir) / "cdc-wdm0"
        qmi_dev.touch()
        diag_dev = Path(self.tmpdir) / "diag"
        diag_dev.touch()

        closed = []

        class FakeSocket:
            def close(self) -> None:
                closed.append(True)

        def fake_socket_ok(family, sock_type):
            self.assertEqual(family, lte_parity_gate.AF_QIPCRTR_FAMILY)
            return FakeSocket()

        res = lte_parity_gate.scan_local_lte_endpoints(
            qmi_globs=(str(rpmsg_dir / "*IPCRTR*"), str(Path(self.tmpdir) / "cdc-wdm*")),
            diag_path=str(diag_dev),
            socket_factory=fake_socket_ok,
        )
        self.assertIn(str(ipcrtr_dev), res["qmi_endpoints"])
        self.assertIn(str(qmi_dev), res["qmi_endpoints"])
        self.assertEqual(res["rpmsg_ipcrtr_endpoints"], [str(ipcrtr_dev)])
        self.assertTrue(res["af_qipcrtr_available"])
        self.assertTrue(res["diag_present"])
        self.assertEqual(closed, [True])

    def test_scan_local_lte_endpoints_handles_missing_af_qipcrtr(self) -> None:
        def fake_socket_fail(_family, _sock_type):
            raise OSError("Address family not supported by protocol")

        res = lte_parity_gate.scan_local_lte_endpoints(
            qmi_globs=(str(Path(self.tmpdir) / "*IPCRTR*"),),
            diag_path=str(Path(self.tmpdir) / "missing_diag"),
            socket_factory=fake_socket_fail,
        )
        self.assertEqual(res["qmi_endpoints"], [])
        self.assertEqual(res["rpmsg_ipcrtr_endpoints"], [])
        self.assertFalse(res["af_qipcrtr_available"])
        self.assertFalse(res["diag_present"])
        self.assertIn(
            "/sys/bus/rpmsg/devices/*IPCRTR*",
            lte_parity_gate.DEFAULT_MAINLINE_QMI_GLOBS,
        )

    def test_dts_validator_requires_mpss_and_mpss_mem_with_unverified_markers(self) -> None:
        res = artifacts.validate_dts_draft()
        self.assertTrue(res["valid"], msg=f"DTS errors: {res['errors']}")
        raw_dts = pkg.DTS_DRAFT_PATH.read_text(encoding="utf-8")
        self.assertIn("&mpss", raw_dts)
        self.assertIn("mpss_mem", raw_dts)

        # Removing &mpss must fail validation
        stripped_mpss = Path(self.tmpdir) / "no_mpss.dts"
        stripped_mpss.write_text(raw_dts.replace("&mpss", "&other"), encoding="utf-8")
        res_missing = artifacts.validate_dts_draft(stripped_mpss)
        self.assertFalse(res_missing["valid"])
        self.assertTrue(any("&mpss" in e for e in res_missing["errors"]))

        # Removing mpss_mem must fail validation
        stripped_mem = Path(self.tmpdir) / "no_mpss_mem.dts"
        stripped_mem.write_text(raw_dts.replace("mpss_mem", "other_mem"), encoding="utf-8")
        res_no_mem = artifacts.validate_dts_draft(stripped_mem)
        self.assertFalse(res_no_mem["valid"])
        self.assertTrue(any("mpss_mem" in e for e in res_no_mem["errors"]))


SAMPLE_QMICLI_CELL_LOC = """[qrtr://0] Successfully got cell location info
Intrafrequency LTE Info
        UE In Idle: 'no'
        PLMN: '310410'
        Tracking Area Code: '12345'
        Global Cell ID: '25600123'
        EUTRA Absolute RF Channel Number: '2000' (E-UTRA band 4: AWS 1)
        Serving Cell ID: '208'
        Cell [0]:
                Physical Cell ID: '208'
                RSRQ: '-10.5 dB'
                RSRP: '-95.2 dBm'
                RSSI: '-68.0 dBm'
        Cell [1]:
                Physical Cell ID: '411'
                RSRQ: '-15.0 dB'
                RSRP: '-112.0 dBm'
                RSSI: '-82.0 dBm'
"""

SAMPLE_QMICLI_SIGNAL = """[qrtr://0] Successfully got signal info
LTE:
        RSSI: '-68 dBm'
        RSRQ: '-10 dB'
        RSRP: '-95 dBm'
        SNR: '11.2 dB'
"""

SAMPLE_QMICLI_RF_BAND = """[qrtr://0] Successfully got RF band info
Radio Interface: 'lte'
Active Band Class: 'eutran-4'
Active Channel: '2000'
"""


class TestCliCollectors(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="mainline_collectors_test_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_parse_qmicli_nas_output_extracts_serving_cell_fields(self) -> None:
        parsed = collectors.parse_qmicli_nas_output(SAMPLE_QMICLI_CELL_LOC)
        self.assertEqual(parsed["pci"], 208)
        self.assertEqual(parsed["earfcn"], 2000)
        self.assertEqual(parsed["tac"], 12345)
        self.assertEqual(parsed["cell_id"], 25600123)
        self.assertEqual(parsed["band"], "B4")
        self.assertEqual(parsed["rsrp"], -95.2)
        self.assertEqual(parsed["rsrq"], -10.5)
        self.assertEqual(parsed["rssi"], -68.0)

    def test_collect_qmi_serving_cell_returns_standby_when_qmicli_or_qrtr_ns_missing(self) -> None:
        res_no_qmi = collectors.collect_qmi_serving_cell(which_fn=lambda _b: None)
        self.assertEqual(res_no_qmi["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_no_qmi["reason"], pkg.STANDBY_QMICLI_MISSING)
        self.assertEqual(res_no_qmi["qmi_fields"], {})

        res_no_qrtr = collectors.collect_qmi_serving_cell(
            which_fn=lambda b: "/usr/bin/qmicli" if b == "qmicli" else None,
        )
        self.assertEqual(res_no_qrtr["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_no_qrtr["reason"], pkg.STANDBY_QRTR_NS_MISSING)
        self.assertEqual(res_no_qrtr["qmi_fields"], {})

    def test_collect_qmi_serving_cell_invokes_qrtr_and_feeds_parity_gate(self) -> None:
        seen_cmds = []

        def fake_runner(argv, **_kwargs):
            seen_cmds.append(list(argv))
            subcmd = argv[-1]
            if subcmd == "--nas-get-cell-location-info":
                return subprocess.CompletedProcess(argv, 0, stdout=SAMPLE_QMICLI_CELL_LOC, stderr="")
            if subcmd == "--nas-get-signal-info":
                return subprocess.CompletedProcess(argv, 0, stdout=SAMPLE_QMICLI_SIGNAL, stderr="")
            if subcmd == "--nas-get-rf-band-info":
                return subprocess.CompletedProcess(argv, 0, stdout=SAMPLE_QMICLI_RF_BAND, stderr="")
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="unsupported")

        res = collectors.collect_qmi_serving_cell(
            device="qrtr://0",
            runner=fake_runner,
            which_fn=lambda b: f"/usr/bin/{b}",
        )
        self.assertEqual(res["status"], pkg.STATUS_OK)
        self.assertEqual(len(seen_cmds), 3)
        for cmd in seen_cmds:
            self.assertEqual(cmd[:3], ["/usr/bin/qmicli", "-d", "qrtr://0"])

        parity = lte_parity_gate.evaluate_lte_parity(
            observation={"qmi_fields": res["qmi_fields"], "diag_frames": {}},
        )
        self.assertEqual(parity["status"], pkg.STATUS_FAIL)
        self.assertEqual(parity["verdict"], pkg.VERDICT_FAIL_DIAG_GAP_BLOCKING)
        self.assertEqual(parity["missing_qmi_fields"], [])

    def test_collect_diag_frames_checks_device_and_parses_counts_without_fabrication(self) -> None:
        missing_diag = Path(self.tmpdir) / "no_diag"
        res_missing = collectors.collect_diag_frames(
            diag_command=["diag-probe"],
            diag_path=str(missing_diag),
            which_fn=lambda _b: "/usr/bin/diag-probe",
        )
        self.assertEqual(res_missing["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_missing["reason"], pkg.STANDBY_DIAG_DEVICE_MISSING)
        self.assertEqual(res_missing["diag_frames"], {})

        present_diag = Path(self.tmpdir) / "diag"
        present_diag.touch()

        res_unconf = collectors.collect_diag_frames(
            diag_command=None,
            diag_path=str(present_diag),
        )
        self.assertEqual(res_unconf["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_unconf["reason"], pkg.STANDBY_DIAG_TOOL_UNCONFIGURED)
        self.assertEqual(res_unconf["diag_frames"], {})

        def fake_diag_json(argv, **_kwargs):
            return subprocess.CompletedProcess(
                argv, 0, stdout='{"0xB0C0": 7, "0xB112": 19}\n', stderr=""
            )

        res_ok = collectors.collect_diag_frames(
            diag_command=["qcsuper-count", "--seconds", "5"],
            diag_path=str(present_diag),
            runner=fake_diag_json,
            which_fn=lambda b: f"/usr/bin/{b}",
        )
        self.assertEqual(res_ok["status"], pkg.STATUS_OK)
        self.assertEqual(res_ok["diag_frames"], {"0xB0C0": 7, "0xB112": 19})

        # Text key-value parsing without fabricating absent codes
        self.assertEqual(
            collectors.parse_diag_capture_output("0xB0C0: 3\n0xB112=0\n"),
            {"0xB0C0": 3, "0xB112": 0},
        )
        self.assertEqual(collectors.parse_diag_capture_output("no diag frames\n"), {})


class TestProbeFailClosedAndErrorHandling(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="mainline_probe_failclosed_")
        self.runtime_root = os.path.join(self.tmpdir, "lab_runtime")
        self.env = {pkg.ENV_OPT_IN: "1", ENV_RUNTIME_ROOT: self.runtime_root}

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_obs(self, name: str, payload: object) -> Path:
        p = Path(self.tmpdir) / name
        p.write_text(json.dumps(payload), encoding="utf-8")
        return p

    def test_status_mode_fails_closed_on_diag_gap_and_incomplete_qmi(self) -> None:
        diag_gap_path = self._write_obs(
            "diag_gap.json",
            {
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
            },
        )
        incomplete_path = self._write_obs(
            "incomplete.json",
            {"qmi_fields": {"pci": 208}, "diag_frames": {"0xB0C0": 5, "0xB112": 9}},
        )

        # Even when fastboot is missing, status mode must fail closed on parity failure
        with mock.patch("shutil.which", return_value=None):
            res_gap = probe.execute_probe(
                "status",
                env=self.env,
                qmi_observation_path=str(diag_gap_path),
            )
            self.assertEqual(res_gap["status"], pkg.STATUS_FAIL)
            self.assertEqual(res_gap["reason"], pkg.VERDICT_FAIL_DIAG_GAP_BLOCKING)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_gap = probe.main(
                    ["status", "--qmi-observation", str(diag_gap_path)],
                    env=self.env,
                )
            self.assertEqual(rc_gap, 1)
            cli_gap = json.loads(buf.getvalue())
            self.assertEqual(cli_gap["status"], pkg.STATUS_FAIL)
            self.assertEqual(cli_gap["reason"], pkg.VERDICT_FAIL_DIAG_GAP_BLOCKING)

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc_inc = probe.main(
                    ["status", "--qmi-observation", str(incomplete_path)],
                    env=self.env,
                )
            self.assertEqual(rc_inc, 1)
            cli_inc = json.loads(buf2.getvalue())
            self.assertEqual(cli_inc["status"], pkg.STATUS_FAIL)
            self.assertEqual(cli_inc["reason"], pkg.VERDICT_FAIL_QMI_FIELDS_INCOMPLETE)

    def test_parity_and_status_return_structured_fail_on_bad_observation_files(self) -> None:
        missing_path = Path(self.tmpdir) / "does_not_exist.json"

        real_file = self._write_obs("real.json", {"qmi_fields": {}, "diag_frames": {}})
        symlink_path = Path(self.tmpdir) / "sym.json"
        os.symlink(real_file, symlink_path)

        malformed_path = Path(self.tmpdir) / "malformed.json"
        malformed_path.write_text("{not valid json", encoding="utf-8")

        non_object_path = Path(self.tmpdir) / "list.json"
        non_object_path.write_text("[1, 2, 3]", encoding="utf-8")

        cases = [
            (missing_path, "FileNotFoundError"),
            (symlink_path, "ValueError"),
            (malformed_path, "JSONDecodeError"),
            (non_object_path, "ValueError"),
        ]

        for action in ("parity", "status"):
            for path, expected_err in cases:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = probe.main(
                        [action, "--qmi-observation", str(path)],
                        env=self.env,
                    )
                self.assertEqual(rc, 1, msg=f"Expected rc=1 for {action} with {path.name}")
                data = json.loads(buf.getvalue())
                self.assertEqual(data["status"], pkg.STATUS_FAIL)
                self.assertEqual(data["reason"], pkg.FAIL_INVALID_QMI_OBSERVATION)
                self.assertEqual(data["error_type"], expected_err)
                self.assertEqual(data["action"], action)

    def test_parity_collect_live_end_to_end_and_standby_when_qmicli_missing(self) -> None:
        # Missing qmicli -> STANDBY with explicit reason
        res_standby = probe.execute_probe(
            "parity",
            env=self.env,
            collect_live=True,
            which_fn=lambda _b: None,
        )
        self.assertEqual(res_standby["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_standby["reason"], pkg.STANDBY_QMICLI_MISSING)
        self.assertIn("collection", res_standby)

        # Live qmicli returning serving cell without /dev/diag -> FAIL_DIAG_GAP_BLOCKING
        def fake_qmi_runner(argv, **_kwargs):
            subcmd = argv[-1]
            if subcmd == "--nas-get-cell-location-info":
                return subprocess.CompletedProcess(argv, 0, stdout=SAMPLE_QMICLI_CELL_LOC, stderr="")
            if subcmd == "--nas-get-signal-info":
                return subprocess.CompletedProcess(argv, 0, stdout=SAMPLE_QMICLI_SIGNAL, stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout=SAMPLE_QMICLI_RF_BAND, stderr="")

        res_live_gap = probe.execute_probe(
            "parity",
            env=self.env,
            collect_live=True,
            qmi_runner=fake_qmi_runner,
            which_fn=lambda b: f"/usr/bin/{b}",
        )
        self.assertEqual(res_live_gap["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_live_gap["reason"], pkg.VERDICT_FAIL_DIAG_GAP_BLOCKING)
        self.assertEqual(res_live_gap["parity"]["missing_qmi_fields"], [])


if __name__ == "__main__":
    unittest.main()
