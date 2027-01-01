"""Offline unit tests for deck/lab/mainline_probe/."""

from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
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
    diag_hdlc,
    feasibility_matrix,
    lte_parity_gate,
    probe,
    qrtr_qmi,
    ram_boot,
)
from deck.lab import runtime as lab_runtime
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

    def test_missing_qmi_observation_returns_structured_fail_and_logs(self) -> None:
        env = {pkg.ENV_OPT_IN: "1", ENV_RUNTIME_ROOT: self.runtime_root}
        missing_path = os.path.join(self.tmpdir, "nonexistent_qmi.json")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = probe.main(["parity", "--qmi-observation", missing_path], env=env)
        self.assertEqual(rc, 1)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["status"], pkg.STATUS_FAIL)
        self.assertEqual(data["reason"], pkg.FAIL_QMI_OBSERVATION_INVALID)
        self.assertIn("not found", data["detail"].lower())

        log_file = Path(self.runtime_root) / pkg.MODULE_NAME / "mainline_probe.jsonl"
        self.assertTrue(log_file.is_file())
        entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["action"], "parity")
        self.assertEqual(entries[0]["status"], pkg.STATUS_FAIL)
        self.assertEqual(entries[0]["reason"], pkg.FAIL_QMI_OBSERVATION_INVALID)

    def test_malformed_qmi_observation_returns_structured_fail_in_parity_and_status(self) -> None:
        env = {pkg.ENV_OPT_IN: "1", ENV_RUNTIME_ROOT: self.runtime_root}
        bad_json = Path(self.tmpdir) / "malformed.json"
        bad_json.write_text("{not valid json", encoding="utf-8")

        res_parity = probe.execute_probe(
            "parity",
            env=env,
            qmi_observation_path=str(bad_json),
        )
        self.assertEqual(res_parity["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_parity["reason"], pkg.FAIL_QMI_OBSERVATION_INVALID)

        non_obj = Path(self.tmpdir) / "list.json"
        non_obj.write_text("[1, 2, 3]", encoding="utf-8")
        res_status = probe.execute_probe(
            "status",
            env=env,
            qmi_observation_path=str(non_obj),
        )
        self.assertEqual(res_status["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_status["reason"], pkg.FAIL_QMI_OBSERVATION_INVALID)

        log_file = Path(self.runtime_root) / pkg.MODULE_NAME / "mainline_probe.jsonl"
        entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(entries), 2)
        self.assertEqual([e["reason"] for e in entries], [
            pkg.FAIL_QMI_OBSERVATION_INVALID,
            pkg.FAIL_QMI_OBSERVATION_INVALID,
        ])

    def test_unset_runtime_root_falls_back_to_host_tempdir(self) -> None:
        fake_temp = os.path.join(self.tmpdir, "host_tmp")
        os.makedirs(fake_temp, exist_ok=True)
        expected_dir = Path(fake_temp) / "ghost_deck_lab" / pkg.MODULE_NAME
        env = {pkg.ENV_OPT_IN: "1"}

        with mock.patch.object(
            probe, "_is_default_runtime_writable", return_value=False
        ), mock.patch("tempfile.gettempdir", return_value=fake_temp):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = probe.main(["status"], env=env)
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue())
            self.assertEqual(data["runtime_dir"], str(expected_dir))

            res_val = probe.execute_probe("validate", env=env)
            self.assertEqual(res_val["status"], pkg.STATUS_OK)

        log_file = expected_dir / "mainline_probe.jsonl"
        self.assertTrue(log_file.is_file())
        entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([e["action"] for e in entries], ["status", "validate"])

    def test_on_device_default_used_when_data_local_writable(self) -> None:
        fake_data_local = Path(self.tmpdir) / "data" / "local"
        fake_data_local.mkdir(parents=True)
        fake_default = fake_data_local / "lab" / pkg.MODULE_NAME

        with mock.patch.object(probe, "lab_runtime_dir", return_value=fake_default):
            resolved = probe.resolve_runtime_dir(env={})
            self.assertEqual(resolved, fake_default)
            # Resolution must defer directory creation to LabInstanceLock.try_acquire
            self.assertFalse(fake_default.exists())

    def test_unwritable_explicit_runtime_root_returns_standby_lock_io_error(self) -> None:
        # A regular file as parent guarantees os.makedirs fails with ENOTDIR/EEXIST
        blocking_file = Path(self.tmpdir) / "not_a_dir"
        blocking_file.write_text("blocker", encoding="utf-8")

        env = {pkg.ENV_OPT_IN: "1", ENV_RUNTIME_ROOT: str(blocking_file)}
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = probe.main(["validate"], env=env)
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["status"], pkg.STATUS_STANDBY)
        self.assertTrue(
            data["reason"].startswith("STANDBY_LOCK_IO_ERROR:"),
            msg=f"Expected STANDBY_LOCK_IO_ERROR, got {data['reason']!r}",
        )

        # Same contract when --runtime-dir is explicitly unwritable
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = probe.main(
                ["--runtime-dir", str(blocking_file / "child"), "status"],
                env={pkg.ENV_OPT_IN: "1"},
            )
        self.assertEqual(rc2, 0)
        data2 = json.loads(buf2.getvalue())
        self.assertEqual(data2["status"], pkg.STATUS_STANDBY)
        self.assertTrue(
            data2["reason"].startswith("STANDBY_LOCK_IO_ERROR:"),
            msg=f"Expected STANDBY_LOCK_IO_ERROR, got {data2['reason']!r}",
        )

    def test_cli_runtime_dir_precedence_over_env_root(self) -> None:
        cli_dir = Path(self.tmpdir) / "cli_override_dir"
        env = {pkg.ENV_OPT_IN: "1", ENV_RUNTIME_ROOT: self.runtime_root}

        # Flag before subcommand
        buf1 = io.StringIO()
        with redirect_stdout(buf1):
            rc1 = probe.main(["--runtime-dir", str(cli_dir), "status"], env=env)
        self.assertEqual(rc1, 0)
        data1 = json.loads(buf1.getvalue())
        self.assertEqual(data1["runtime_dir"], str(cli_dir))

        # Flag after subcommand
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = probe.main(["validate", "--runtime-dir", str(cli_dir)], env=env)
        self.assertEqual(rc2, 0)
        data2 = json.loads(buf2.getvalue())
        self.assertEqual(data2["status"], pkg.STATUS_OK)

        # State must be written inside cli_dir, never inside ENV_RUNTIME_ROOT
        self.assertFalse(os.path.exists(self.runtime_root))
        log_file = cli_dir / "mainline_probe.jsonl"
        self.assertTrue(log_file.is_file())
        entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([e["action"] for e in entries], ["status", "validate"])

    def test_direct_script_execution_without_pythonpath(self) -> None:
        script_path = REPO_ROOT / "deck" / "lab" / "mainline_probe" / "probe.py"
        clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        clean_env.pop(pkg.ENV_OPT_IN, None)
        proc = subprocess.run(
            [sys.executable, str(script_path), "status"],
            env=clean_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr: {proc.stderr}")
        data = json.loads(proc.stdout)
        self.assertEqual(data["status"], pkg.STATUS_STANDBY)
        self.assertEqual(data["reason"], pkg.STANDBY_OPT_IN_REQUIRED)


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

    def test_panel_manifest_validator_rejects_fabricated_unverified_timings(self) -> None:
        bad_manifest = Path(self.tmpdir) / "bad_unverified_timings.json"
        data = json.loads(pkg.PANEL_MANIFEST_PATH.read_text(encoding="utf-8"))
        data["timings"]["hfront_porch"] = 80
        data["timings"]["clock_khz"] = 154000
        bad_manifest.write_text(json.dumps(data), encoding="utf-8")
        res = artifacts.validate_panel_manifest(bad_manifest)
        self.assertFalse(res["valid"])
        self.assertTrue(
            any("ZERO-MOCK" in e and "hfront_porch" in e for e in res["errors"]),
            msg=f"Expected ZERO-MOCK hfront_porch error, got: {res['errors']}",
        )
        self.assertTrue(
            any("ZERO-MOCK" in e and "clock_khz" in e for e in res["errors"]),
            msg=f"Expected ZERO-MOCK clock_khz error, got: {res['errors']}",
        )

    def test_panel_manifest_validator_rejects_fabricated_unverified_reset_sequence(self) -> None:
        bad_manifest = Path(self.tmpdir) / "bad_unverified_reset_seq.json"
        data = json.loads(pkg.PANEL_MANIFEST_PATH.read_text(encoding="utf-8"))
        data["init_sequence_placeholders"]["reset_sequence"] = [1, 10, 0, 10]
        bad_manifest.write_text(json.dumps(data), encoding="utf-8")
        res = artifacts.validate_panel_manifest(bad_manifest)
        self.assertFalse(res["valid"])
        self.assertTrue(
            any("ZERO-MOCK" in e and "reset_sequence" in e for e in res["errors"]),
            msg=f"Expected ZERO-MOCK reset_sequence error, got: {res['errors']}",
        )

    def _build_verified_manifest(self) -> dict:
        data = json.loads(pkg.PANEL_MANIFEST_PATH.read_text(encoding="utf-8"))
        data["panel"]["verification_status"] = "VERIFIED"
        data["extraction_provenance"] = {
            "source_dtb_sha256": "a" * 64,
            "extracted_at_utc": "2026-12-20T12:00:00Z",
            "device_model": "Lenovo Tab 4 10 Plus (TB-X704V)",
        }
        data["physical"]["verified"] = True
        data["dsi"]["verified"] = True
        data["timings"].update(
            {
                "hfront_porch": 80,
                "hsync_len": 32,
                "hback_porch": 48,
                "vfront_porch": 10,
                "vsync_len": 6,
                "vback_porch": 14,
                "clock_khz": 154000,
                "verified": True,
            }
        )
        for reg in data["regulators"]:
            reg["verified"] = True
        for gpio in data["gpios"].values():
            gpio["verified"] = True
        data["init_sequence_placeholders"].update(
            {
                "on_commands": ["0x11", "0x29"],
                "off_commands": ["0x28", "0x10"],
                "reset_sequence": ["1 10", "0 10", "1 20"],
                "verified": True,
            }
        )
        data["unverified_hardware_assumptions"] = []
        return data

    def _write_and_validate_manifest(self, name: str, data: dict) -> dict:
        manifest_path = Path(self.tmpdir) / name
        manifest_path.write_text(json.dumps(data), encoding="utf-8")
        return artifacts.validate_panel_manifest(manifest_path)

    def test_verified_panel_manifest_with_provenance_passes(self) -> None:
        res = self._write_and_validate_manifest(
            "verified_manifest.json", self._build_verified_manifest()
        )
        self.assertTrue(res["valid"], msg=f"Unexpected errors: {res['errors']}")

    def test_verified_panel_manifest_without_provenance_fails(self) -> None:
        data = self._build_verified_manifest()
        del data["extraction_provenance"]
        res = self._write_and_validate_manifest("verified_no_prov.json", data)
        self.assertFalse(res["valid"])
        self.assertTrue(any("extraction_provenance" in e for e in res["errors"]))

    def test_verified_panel_manifest_rejects_bad_timings_and_empty_commands(self) -> None:
        data = self._build_verified_manifest()
        data["timings"]["clock_khz"] = 0
        data["timings"]["hfront_porch"] = True
        data["init_sequence_placeholders"]["on_commands"] = []
        res = self._write_and_validate_manifest("verified_bad_values.json", data)
        self.assertFalse(res["valid"])
        joined = " ".join(res["errors"])
        self.assertIn("clock_khz", joined)
        self.assertIn("hfront_porch", joined)
        self.assertIn("on_commands", joined)

    def test_verified_status_rejected_when_section_unverified(self) -> None:
        data = self._build_verified_manifest()
        data["init_sequence_placeholders"]["verified"] = False
        data["init_sequence_placeholders"]["on_commands"] = []
        data["init_sequence_placeholders"]["off_commands"] = []
        data["unverified_hardware_assumptions"] = ["assumption 1", "assumption 2"]
        res = self._write_and_validate_manifest("partial_bad_status.json", data)
        self.assertFalse(res["valid"])
        self.assertTrue(any("UNVERIFIED" in e for e in res["errors"]))

    def test_verified_status_rejected_when_hardware_subsection_unverified(self) -> None:
        cases = [
            ("physical", lambda d: d["physical"].__setitem__("verified", False)),
            ("dsi", lambda d: d["dsi"].__setitem__("verified", False)),
            ("regulator_0", lambda d: d["regulators"][0].__setitem__("verified", False)),
            ("regulator_2", lambda d: d["regulators"][2].__setitem__("verified", False)),
            ("gpio_reset", lambda d: d["gpios"]["reset"].__setitem__("verified", False)),
            ("gpio_vsn", lambda d: d["gpios"]["vsn_enable"].__setitem__("verified", False)),
        ]
        for label, mutate in cases:
            with self.subTest(section=label):
                data = self._build_verified_manifest()
                mutate(data)
                data["unverified_hardware_assumptions"] = ["assumption 1", "assumption 2"]
                res = self._write_and_validate_manifest(f"unverified_{label}.json", data)
                self.assertFalse(res["valid"], msg=f"Expected failure when {label} is unverified")
                self.assertTrue(
                    any("UNVERIFIED" in e for e in res["errors"]),
                    msg=f"Expected UNVERIFIED status error for {label}, got {res['errors']}",
                )

    def test_verified_subsection_without_provenance_fails(self) -> None:
        cases = [
            ("physical", lambda d: d["physical"].__setitem__("verified", True)),
            ("dsi", lambda d: d["dsi"].__setitem__("verified", True)),
            ("regulator", lambda d: d["regulators"][0].__setitem__("verified", True)),
            ("gpio", lambda d: d["gpios"]["reset"].__setitem__("verified", True)),
        ]
        for label, mutate in cases:
            with self.subTest(section=label):
                data = json.loads(pkg.PANEL_MANIFEST_PATH.read_text(encoding="utf-8"))
                mutate(data)
                res = self._write_and_validate_manifest(f"prov_bypass_{label}.json", data)
                self.assertFalse(res["valid"], msg=f"Expected provenance failure for {label}")
                self.assertTrue(
                    any("extraction_provenance" in e for e in res["errors"]),
                    msg=f"Expected provenance error for {label}, got {res['errors']}",
                )

    def test_malformed_sections_and_non_bool_verified_return_structured_errors(self) -> None:
        cases = [
            ("physical_non_dict", lambda d: d.__setitem__("physical", "bad"), "physical"),
            ("physical_non_bool", lambda d: d["physical"].__setitem__("verified", "true"), "physical.verified"),
            ("dsi_non_dict", lambda d: d.__setitem__("dsi", []), "dsi"),
            ("dsi_non_bool", lambda d: d["dsi"].__setitem__("verified", 1), "dsi.verified"),
            ("regulators_empty", lambda d: d.__setitem__("regulators", []), "regulators"),
            ("regulators_non_list", lambda d: d.__setitem__("regulators", {}), "regulators"),
            ("regulators_bad_item", lambda d: d["regulators"].__setitem__(0, "vsp"), "regulators[0]"),
            ("regulators_non_bool", lambda d: d["regulators"][1].__setitem__("verified", None), "regulators[1].verified"),
            ("gpios_empty", lambda d: d.__setitem__("gpios", {}), "gpios"),
            ("gpios_non_dict", lambda d: d.__setitem__("gpios", []), "gpios"),
            ("gpios_bad_item", lambda d: d["gpios"].__setitem__("reset", "tlmm 61"), "gpios.reset"),
            ("gpios_non_bool", lambda d: d["gpios"]["backlight_enable"].__setitem__("verified", "false"), "gpios.backlight_enable.verified"),
        ]
        for label, mutate, expected_token in cases:
            with self.subTest(case=label):
                data = self._build_verified_manifest()
                mutate(data)
                res = self._write_and_validate_manifest(f"malformed_{label}.json", data)
                self.assertFalse(res["valid"], msg=f"Expected failure for {label}")
                self.assertTrue(
                    any(expected_token in e for e in res["errors"]),
                    msg=f"Expected '{expected_token}' in errors for {label}, got {res['errors']}",
                )

    def test_provenance_rejects_invalid_sha256_and_accepts_valid_hex(self) -> None:
        invalid_digests = [
            "not-a-sha256",
            "a" * 63,
            "a" * 65,
            "g" * 64,
            ("a" * 64) + "\n",
            " " + ("a" * 64),
        ]
        for idx, bad_sha in enumerate(invalid_digests):
            with self.subTest(sha=bad_sha):
                data = self._build_verified_manifest()
                data["extraction_provenance"]["source_dtb_sha256"] = bad_sha
                res = self._write_and_validate_manifest(f"bad_sha_{idx}.json", data)
                self.assertFalse(res["valid"])
                self.assertTrue(
                    any("source_dtb_sha256" in e for e in res["errors"]),
                    msg=f"Expected source_dtb_sha256 error, got {res['errors']}",
                )

        # Uppercase + lowercase 64-hex digest must pass
        data_ok = self._build_verified_manifest()
        data_ok["extraction_provenance"]["source_dtb_sha256"] = "0123456789abcdefABCDEF" + ("0" * 42)
        res_ok = self._write_and_validate_manifest("good_sha.json", data_ok)
        self.assertTrue(res_ok["valid"], msg=f"Unexpected errors: {res_ok['errors']}")

    def test_provenance_rejects_non_utc_or_invalid_timestamps_and_accepts_utc(self) -> None:
        invalid_timestamps = [
            "not-a-timestamp",
            "2026-12-20",
            "2026-12-20T12:00:00",
            "2026-12-20T12:00:00+02:00",
            "2026-12-20T12:00:00-08:00",
            "2026-12-20T12:00:00+00:00Z",
        ]
        for idx, bad_ts in enumerate(invalid_timestamps):
            with self.subTest(ts=bad_ts):
                data = self._build_verified_manifest()
                data["extraction_provenance"]["extracted_at_utc"] = bad_ts
                res = self._write_and_validate_manifest(f"bad_ts_{idx}.json", data)
                self.assertFalse(res["valid"])
                self.assertTrue(
                    any("extracted_at_utc" in e for e in res["errors"]),
                    msg=f"Expected extracted_at_utc error for {bad_ts!r}, got {res['errors']}",
                )

        valid_timestamps = [
            "2026-12-20T12:00:00Z",
            "2026-12-20T12:00:00.123456Z",
            "2026-12-20T12:00:00+00:00",
        ]
        for idx, good_ts in enumerate(valid_timestamps):
            with self.subTest(ts=good_ts):
                data = self._build_verified_manifest()
                data["extraction_provenance"]["extracted_at_utc"] = good_ts
                res = self._write_and_validate_manifest(f"good_ts_{idx}.json", data)
                self.assertTrue(res["valid"], msg=f"Unexpected errors for {good_ts!r}: {res['errors']}")

    def test_verified_init_sequence_rejects_empty_null_commands_and_reset_sequence(self) -> None:
        command_cases = [
            ("on_empty_str", "on_commands", ["0x11", ""]),
            ("on_whitespace", "on_commands", ["   "]),
            ("on_null", "on_commands", ["0x11", None]),
            ("on_non_str", "on_commands", [0x11]),
            ("off_empty_str", "off_commands", [""]),
            ("off_whitespace", "off_commands", ["0x28", "\t"]),
            ("off_null", "off_commands", [None]),
            ("reset_empty_list", "reset_sequence", []),
            ("reset_missing_none", "reset_sequence", None),
            ("reset_empty_str", "reset_sequence", ["1 10", ""]),
            ("reset_whitespace", "reset_sequence", ["   "]),
            ("reset_null_item", "reset_sequence", ["1 10", None]),
        ]
        for label, field, value in command_cases:
            with self.subTest(case=label):
                data = self._build_verified_manifest()
                data["init_sequence_placeholders"][field] = value
                res = self._write_and_validate_manifest(f"bad_cmd_{label}.json", data)
                self.assertFalse(res["valid"], msg=f"Expected failure for {label}")
                self.assertTrue(
                    any(field in e for e in res["errors"]),
                    msg=f"Expected '{field}' error for {label}, got {res['errors']}",
                )

    def test_dts_with_zero_unverified_and_two_verified_markers_passes(self) -> None:
        graduated_dts = Path(self.tmpdir) / "graduated.dts"
        graduated_dts.write_text(
            """// SPDX-License-Identifier: GPL-2.0-only
/*
 * VERIFIED: Adreno 506 a506_zap PIL firmware segments confirmed on device.
 * VERIFIED: Goodix touchscreen, NT51021B panel, and WCN3680 bindings extracted from DTB.
 */
/dts-v1/;
#include "msm8953.dtsi"
#include "pm8953.dtsi"
#include "pmi8950.dtsi"

/ {
    model = "Lenovo Tab 4 10 Plus (TB-X704V)";
    compatible = "lenovo,tb-x704v", "qcom,msm8953";
    a506_zap_ref = "a506_zap";
    touch = "goodix";
    panel = "nt51021b";
    wifi = "wcn3680";
};
""",
            encoding="utf-8",
        )
        res = artifacts.validate_dts_draft(graduated_dts)
        self.assertTrue(res["valid"], msg=f"Unexpected DTS errors: {res['errors']}")
        self.assertEqual(res["warnings"], [])
        self.assertEqual(res["metrics"]["unverified_markers"], 0)
        self.assertEqual(res["metrics"]["verified_markers"], 2)

    def test_dts_with_fewer_than_two_verified_markers_fails(self) -> None:
        insufficient_dts = Path(self.tmpdir) / "insufficient.dts"
        insufficient_dts.write_text(
            """// SPDX-License-Identifier: GPL-2.0-only
/* VERIFIED: only one marker present */
/dts-v1/;
#include "msm8953.dtsi"
#include "pm8953.dtsi"
#include "pmi8950.dtsi"

/ {
    compatible = "lenovo,tb-x704v", "qcom,msm8953";
    a506_zap_ref = "a506_zap";
    touch = "goodix";
    panel = "nt51021b";
    wifi = "wcn3680";
};
""",
            encoding="utf-8",
        )
        res = artifacts.validate_dts_draft(insufficient_dts)
        self.assertFalse(res["valid"])
        self.assertTrue(any("VERIFIED" in e for e in res["errors"]))

    def _run_cli(self, argv: list[str], runtime_root: str) -> tuple[int, dict, list[dict]]:
        env = {pkg.ENV_OPT_IN: "1", ENV_RUNTIME_ROOT: runtime_root}
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = probe.main(argv, env=env)
        data = json.loads(buf.getvalue())
        log_file = Path(runtime_root) / pkg.MODULE_NAME / "mainline_probe.jsonl"
        self.assertTrue(log_file.is_file())
        entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        return rc, data, entries

    def test_dts_non_utf8_and_unreadable_return_structured_fail_via_cli(self) -> None:
        bad_utf8 = Path(self.tmpdir) / "non_utf8.dts"
        bad_utf8.write_bytes(b"\xff\xfe\x00/dts-v1/;")

        unit_res = artifacts.validate_dts_draft(bad_utf8)
        self.assertFalse(unit_res["valid"])
        self.assertTrue(any("Unable to read DTS draft" in e for e in unit_res["errors"]))

        runtime_root = os.path.join(self.tmpdir, "rt_dts")
        rc, data, entries = self._run_cli(["validate", "--dts", str(bad_utf8)], runtime_root)
        self.assertEqual(rc, 1)
        self.assertEqual(data["status"], pkg.STATUS_FAIL)
        self.assertEqual(data["reason"], pkg.FAIL_ARTIFACT_VALIDATION)
        self.assertFalse(data["artifacts"]["dts"]["valid"])
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["status"], pkg.STATUS_FAIL)
        self.assertEqual(entries[0]["reason"], pkg.FAIL_ARTIFACT_VALIDATION)

        unreadable = Path(self.tmpdir) / "unreadable.dts"
        unreadable.write_text("/dts-v1/;\n", encoding="utf-8")
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            real_open = os.open

            def _deny_unreadable(p, *args, **kwargs):
                if os.fspath(p) == str(unreadable):
                    raise PermissionError(f"Permission denied: {p}")
                return real_open(p, *args, **kwargs)

            with mock.patch.object(lab_runtime.os, "open", side_effect=_deny_unreadable):
                rc2, data2, entries2 = self._run_cli(
                    ["validate", "--dts", str(unreadable)], runtime_root
                )
        else:
            os.chmod(unreadable, 0)
            try:
                rc2, data2, entries2 = self._run_cli(
                    ["validate", "--dts", str(unreadable)], runtime_root
                )
            finally:
                os.chmod(unreadable, 0o644)

        self.assertEqual(rc2, 1)
        self.assertEqual(data2["status"], pkg.STATUS_FAIL)
        self.assertEqual(data2["reason"], pkg.FAIL_ARTIFACT_VALIDATION)
        self.assertFalse(data2["artifacts"]["dts"]["valid"])
        self.assertEqual(len(entries2), 2)
        self.assertEqual(entries2[-1]["status"], pkg.STATUS_FAIL)

    def test_panel_manifest_non_utf8_and_unreadable_return_structured_fail_via_cli(self) -> None:
        bad_utf8 = Path(self.tmpdir) / "non_utf8_manifest.json"
        bad_utf8.write_bytes(b"\xff\xfe{}")

        unit_res = artifacts.validate_panel_manifest(bad_utf8)
        self.assertFalse(unit_res["valid"])
        self.assertTrue(any("Unable to read panel manifest" in e for e in unit_res["errors"]))

        runtime_root = os.path.join(self.tmpdir, "rt_panel")
        rc, data, entries = self._run_cli(
            ["validate", "--panel-manifest", str(bad_utf8)], runtime_root
        )
        self.assertEqual(rc, 1)
        self.assertEqual(data["status"], pkg.STATUS_FAIL)
        self.assertEqual(data["reason"], pkg.FAIL_ARTIFACT_VALIDATION)
        self.assertFalse(data["artifacts"]["panel_manifest"]["valid"])
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["status"], pkg.STATUS_FAIL)
        self.assertEqual(entries[0]["reason"], pkg.FAIL_ARTIFACT_VALIDATION)

        unreadable = Path(self.tmpdir) / "unreadable_manifest.json"
        unreadable.write_text("{}", encoding="utf-8")
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            real_open = os.open

            def _deny_unreadable(p, *args, **kwargs):
                if os.fspath(p) == str(unreadable):
                    raise PermissionError(f"Permission denied: {p}")
                return real_open(p, *args, **kwargs)

            with mock.patch.object(lab_runtime.os, "open", side_effect=_deny_unreadable):
                rc2, data2, entries2 = self._run_cli(
                    ["validate", "--panel-manifest", str(unreadable)], runtime_root
                )
        else:
            os.chmod(unreadable, 0)
            try:
                rc2, data2, entries2 = self._run_cli(
                    ["validate", "--panel-manifest", str(unreadable)], runtime_root
                )
            finally:
                os.chmod(unreadable, 0o644)

        self.assertEqual(rc2, 1)
        self.assertEqual(data2["status"], pkg.STATUS_FAIL)
        self.assertEqual(data2["reason"], pkg.FAIL_ARTIFACT_VALIDATION)
        self.assertFalse(data2["artifacts"]["panel_manifest"]["valid"])
        self.assertEqual(len(entries2), 2)
        self.assertEqual(entries2[-1]["status"], pkg.STATUS_FAIL)

    def test_dts_and_panel_manifest_reject_oversized_and_special_files(self) -> None:
        oversized_limit = pkg.DEFAULT_MAX_JSON_READ_BYTES
        oversized_dts = Path(self.tmpdir) / "oversized.dts"
        oversized_dts.write_bytes(b"a" * (oversized_limit + 1))

        dts_res = artifacts.validate_dts_draft(oversized_dts)
        self.assertFalse(dts_res["valid"])
        self.assertTrue(any("limit" in e.lower() for e in dts_res["errors"]))

        oversized_manifest = Path(self.tmpdir) / "oversized_manifest.json"
        oversized_manifest.write_bytes(b" " * (oversized_limit + 1))
        manifest_res = artifacts.validate_panel_manifest(oversized_manifest)
        self.assertFalse(manifest_res["valid"])
        self.assertTrue(any("limit" in e.lower() for e in manifest_res["errors"]))

        # Verify bounded read never reads more than max_bytes + 1 even if fstat lies
        real_fstat = os.fstat
        real_read = os.read
        read_bytes = {"dts": 0, "manifest": 0}

        def _spoof_small_fstat(fd: int) -> object:
            st = real_fstat(fd)
            return os.stat_result(
                (st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid, 1, st.st_atime, st.st_mtime, st.st_ctime)
            )

        for key, path_obj, fn in (
            ("dts", oversized_dts, artifacts.validate_dts_draft),
            ("manifest", oversized_manifest, artifacts.validate_panel_manifest),
        ):
            def _counting_read(fd: int, n: int, _k: str = key) -> bytes:
                chunk = real_read(fd, n)
                read_bytes[_k] += len(chunk)
                return chunk

            with mock.patch.object(lab_runtime.os, "fstat", side_effect=_spoof_small_fstat), mock.patch.object(
                lab_runtime.os, "read", side_effect=_counting_read
            ):
                res = fn(path_obj)
            self.assertFalse(res["valid"])
            self.assertLessEqual(read_bytes[key], oversized_limit + 1)

        # FIFOs, directories, symlinks, and /dev/null fail closed without hanging
        fifo_path = Path(self.tmpdir) / "artifact.fifo"
        os.mkfifo(fifo_path)
        sub_dir = Path(self.tmpdir) / "artifact_dir"
        sub_dir.mkdir()
        sym_path = Path(self.tmpdir) / "artifact_sym.dts"
        os.symlink(pkg.DTS_DRAFT_PATH, sym_path)
        special_paths = [fifo_path, sub_dir, sym_path]
        if os.path.exists("/dev/null"):
            special_paths.append(Path("/dev/null"))

        for sp in special_paths:
            res_dts = artifacts.validate_dts_draft(sp)
            self.assertFalse(res_dts["valid"], msg=f"Expected DTS fail for {sp}")
            res_man = artifacts.validate_panel_manifest(sp)
            self.assertFalse(res_man["valid"], msg=f"Expected manifest fail for {sp}")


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

    def _run_ram_boot_cli(
        self, argv: list[str], runtime_root: str
    ) -> tuple[int, dict, list[dict]]:
        env = {pkg.ENV_OPT_IN: "1", ENV_RUNTIME_ROOT: runtime_root}
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = probe.main(argv, env=env)
        data = json.loads(buf.getvalue())
        log_file = Path(runtime_root) / pkg.MODULE_NAME / "mainline_probe.jsonl"
        self.assertTrue(log_file.is_file())
        entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        return rc, data, entries

    def test_missing_or_unmatched_manifest_preserves_standby_checksum_missing(self) -> None:
        missing_manifest = Path(self.tmpdir) / "does_not_exist.sha256"
        res_missing = ram_boot.verify_image_sha256(
            self.img_path, manifest_path=missing_manifest
        )
        self.assertEqual(res_missing["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_missing["reason"], pkg.STANDBY_CHECKSUM_MISSING)

        unmatched_manifest = Path(self.tmpdir) / "other.sha256"
        unmatched_manifest.write_text(f"{'a' * 64}  some-other-image.img\n", encoding="utf-8")
        runtime_root = os.path.join(self.tmpdir, "rt_standby")
        rc, data, entries = self._run_ram_boot_cli(
            [
                "ram-boot",
                "--image",
                str(self.img_path),
                "--sha256-manifest",
                str(unmatched_manifest),
                "--dry-run",
            ],
            runtime_root,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], pkg.STATUS_STANDBY)
        self.assertEqual(data["reason"], pkg.STANDBY_CHECKSUM_MISSING)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["status"], pkg.STATUS_STANDBY)
        self.assertEqual(entries[0]["reason"], pkg.STANDBY_CHECKSUM_MISSING)

    def test_symlinked_manifest_fails_closed_via_unit_and_cli(self) -> None:
        real_manifest = Path(self.tmpdir) / "real.sha256"
        real_manifest.write_text(f"{self.img_sha256}  {self.img_path.name}\n", encoding="utf-8")
        sym_manifest = Path(self.tmpdir) / "sym.sha256"
        os.symlink(real_manifest, sym_manifest)

        with self.assertRaises(ram_boot.UnsafeManifestPathError):
            ram_boot.load_expected_sha256_from_manifest(sym_manifest, self.img_path.name)

        mock_runner = mock.MagicMock()
        res_sym = ram_boot.run_ram_boot(
            image_path=self.img_path,
            manifest_path=sym_manifest,
            runner=mock_runner,
        )
        self.assertEqual(res_sym["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_sym["reason"], pkg.FAIL_UNSAFE_IMAGE_PATH)
        mock_runner.assert_not_called()

        runtime_root = os.path.join(self.tmpdir, "rt_sym_manifest")
        rc, data, entries = self._run_ram_boot_cli(
            [
                "ram-boot",
                "--image",
                str(self.img_path),
                "--sha256-manifest",
                str(sym_manifest),
                "--dry-run",
            ],
            runtime_root,
        )
        self.assertEqual(rc, 1)
        self.assertEqual(data["status"], pkg.STATUS_FAIL)
        self.assertEqual(data["reason"], pkg.FAIL_UNSAFE_IMAGE_PATH)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["status"], pkg.STATUS_FAIL)
        self.assertEqual(entries[0]["reason"], pkg.FAIL_UNSAFE_IMAGE_PATH)

        # Broken symlink manifest must also fail closed
        broken_sym = Path(self.tmpdir) / "broken_sym.sha256"
        os.symlink(Path(self.tmpdir) / "nonexistent_target.sha256", broken_sym)
        res_broken = ram_boot.verify_image_sha256(self.img_path, manifest_path=broken_sym)
        self.assertEqual(res_broken["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_broken["reason"], pkg.FAIL_UNSAFE_IMAGE_PATH)

    def test_duplicate_conflicting_and_identical_manifest_entries_fail_closed_via_cli(self) -> None:
        runtime_root = os.path.join(self.tmpdir, "rt_dup_manifest")

        conflicting = Path(self.tmpdir) / "conflicting.sha256"
        conflicting.write_text(
            f"{self.img_sha256}  {self.img_path.name}\n"
            f"{'b' * 64}  ./{self.img_path.name}\n",
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            ram_boot.load_expected_sha256_from_manifest(conflicting, self.img_path.name)

        rc1, data1, entries1 = self._run_ram_boot_cli(
            [
                "ram-boot",
                "--image",
                str(self.img_path),
                "--sha256-manifest",
                str(conflicting),
                "--dry-run",
            ],
            runtime_root,
        )
        self.assertEqual(rc1, 1)
        self.assertEqual(data1["status"], pkg.STATUS_FAIL)
        self.assertEqual(data1["reason"], pkg.FAIL_CHECKSUM_MISMATCH)
        self.assertEqual(len(entries1), 1)
        self.assertEqual(entries1[0]["reason"], pkg.FAIL_CHECKSUM_MISMATCH)

        identical_dup = Path(self.tmpdir) / "identical_dup.sha256"
        identical_dup.write_text(
            f"{self.img_sha256}  {self.img_path.name}\n"
            f"{self.img_sha256}  {self.img_path.name}\n",
            encoding="utf-8",
        )
        rc2, data2, entries2 = self._run_ram_boot_cli(
            [
                "ram-boot",
                "--image",
                str(self.img_path),
                "--sha256-manifest",
                str(identical_dup),
                "--dry-run",
            ],
            runtime_root,
        )
        self.assertEqual(rc2, 1)
        self.assertEqual(data2["status"], pkg.STATUS_FAIL)
        self.assertEqual(data2["reason"], pkg.FAIL_CHECKSUM_MISMATCH)
        self.assertEqual(len(entries2), 2)
        self.assertEqual(entries2[-1]["reason"], pkg.FAIL_CHECKSUM_MISMATCH)

    def test_non_utf8_and_unreadable_checksum_manifest_fail_closed_via_cli(self) -> None:
        runtime_root = os.path.join(self.tmpdir, "rt_bad_manifest")

        non_utf8 = Path(self.tmpdir) / "non_utf8.sha256"
        non_utf8.write_bytes(b"\xff\xfe\x00not-utf8")
        rc1, data1, entries1 = self._run_ram_boot_cli(
            [
                "ram-boot",
                "--image",
                str(self.img_path),
                "--sha256-manifest",
                str(non_utf8),
                "--dry-run",
            ],
            runtime_root,
        )
        self.assertEqual(rc1, 1)
        self.assertEqual(data1["status"], pkg.STATUS_FAIL)
        self.assertEqual(data1["reason"], pkg.FAIL_CHECKSUM_MISMATCH)
        self.assertEqual(len(entries1), 1)
        self.assertEqual(entries1[0]["status"], pkg.STATUS_FAIL)

        unreadable = Path(self.tmpdir) / "unreadable.sha256"
        unreadable.write_text(f"{self.img_sha256}  {self.img_path.name}\n", encoding="utf-8")
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            real_open = os.open

            def _deny_manifest(p, *args, **kwargs):
                if os.fspath(p) == str(unreadable):
                    raise PermissionError(f"Permission denied: {p}")
                return real_open(p, *args, **kwargs)

            with mock.patch.object(lab_runtime.os, "open", side_effect=_deny_manifest):
                rc2, data2, entries2 = self._run_ram_boot_cli(
                    [
                        "ram-boot",
                        "--image",
                        str(self.img_path),
                        "--sha256-manifest",
                        str(unreadable),
                        "--dry-run",
                    ],
                    runtime_root,
                )
        else:
            os.chmod(unreadable, 0)
            try:
                rc2, data2, entries2 = self._run_ram_boot_cli(
                    [
                        "ram-boot",
                        "--image",
                        str(self.img_path),
                        "--sha256-manifest",
                        str(unreadable),
                        "--dry-run",
                    ],
                    runtime_root,
                )
            finally:
                os.chmod(unreadable, 0o644)

        self.assertEqual(rc2, 1)
        self.assertEqual(data2["status"], pkg.STATUS_FAIL)
        self.assertEqual(data2["reason"], pkg.FAIL_CHECKSUM_MISMATCH)
        self.assertEqual(len(entries2), 2)
        self.assertEqual(entries2[-1]["reason"], pkg.FAIL_CHECKSUM_MISMATCH)

    def test_unreadable_image_and_stat_error_fail_closed_via_cli(self) -> None:
        runtime_root = os.path.join(self.tmpdir, "rt_unreadable_img")
        unreadable_img = Path(self.tmpdir) / "unreadable.img"
        unreadable_img.write_bytes(self.img_bytes)

        if hasattr(os, "geteuid") and os.geteuid() == 0:
            real_open = os.open

            def _deny_image(file, *args, **kwargs):
                if os.fspath(file) == str(unreadable_img):
                    raise PermissionError(f"Permission denied: {file}")
                return real_open(file, *args, **kwargs)

            with mock.patch.object(lab_runtime.os, "open", side_effect=_deny_image):
                rc, data, entries = self._run_ram_boot_cli(
                    [
                        "ram-boot",
                        "--image",
                        str(unreadable_img),
                        "--expected-sha256",
                        self.img_sha256,
                        "--dry-run",
                    ],
                    runtime_root,
                )
        else:
            os.chmod(unreadable_img, 0)
            try:
                rc, data, entries = self._run_ram_boot_cli(
                    [
                        "ram-boot",
                        "--image",
                        str(unreadable_img),
                        "--expected-sha256",
                        self.img_sha256,
                        "--dry-run",
                    ],
                    runtime_root,
                )
            finally:
                os.chmod(unreadable_img, 0o644)

        self.assertEqual(rc, 1)
        self.assertEqual(data["status"], pkg.STATUS_FAIL)
        self.assertEqual(data["reason"], pkg.FAIL_UNSAFE_IMAGE_PATH)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["status"], pkg.STATUS_FAIL)
        self.assertEqual(entries[0]["reason"], pkg.FAIL_UNSAFE_IMAGE_PATH)

        # OSError during descriptor os.fstat() must fail closed without calling Path.stat()
        with mock.patch.object(
            lab_runtime.os, "fstat", side_effect=OSError("I/O error during fstat")
        ):
            res_stat = ram_boot.verify_image_sha256(
                self.img_path, expected_sha256=self.img_sha256
            )
        self.assertEqual(res_stat["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_stat["reason"], pkg.FAIL_UNSAFE_IMAGE_PATH)

        # Happy path obtains size_bytes from os.fstat without any Path.stat() call
        with mock.patch.object(
            Path, "stat", side_effect=AssertionError("Path.stat must not be called")
        ):
            res_ok = ram_boot.verify_image_sha256(
                self.img_path, expected_sha256=self.img_sha256
            )
        self.assertEqual(res_ok["status"], pkg.STATUS_OK)
        self.assertEqual(res_ok["size_bytes"], len(self.img_bytes))

    def test_ram_boot_rejects_fifo_directory_dev_null_and_oversized_manifest_and_image(
        self,
    ) -> None:
        fifo_path = Path(self.tmpdir) / "pipe.fifo"
        os.mkfifo(fifo_path)
        dir_path = Path(self.tmpdir) / "a_directory"
        dir_path.mkdir()
        sym_path = Path(self.tmpdir) / "sym_target.img"
        os.symlink(self.img_path, sym_path)

        unsafe_paths = [sym_path, fifo_path, dir_path]
        if os.path.exists("/dev/null"):
            unsafe_paths.append(Path("/dev/null"))

        for idx, unsafe_path in enumerate(unsafe_paths):
            # Unsafe --image (even without checksum) must fail closed with exit code 1
            rt_img = os.path.join(self.tmpdir, f"rt_unsafe_img_{idx}")
            rc_img, data_img, _ = self._run_ram_boot_cli(
                ["ram-boot", "--image", str(unsafe_path), "--dry-run"],
                rt_img,
            )
            self.assertEqual(rc_img, 1, msg=f"Expected exit 1 for unsafe image {unsafe_path}")
            self.assertEqual(data_img["status"], pkg.STATUS_FAIL)
            self.assertEqual(data_img["reason"], pkg.FAIL_UNSAFE_IMAGE_PATH)

            # Unsafe --sha256-manifest must fail closed with exit code 1
            with self.assertRaises(ram_boot.UnsafeManifestPathError):
                ram_boot.load_expected_sha256_from_manifest(unsafe_path, self.img_path.name)
            rt_man = os.path.join(self.tmpdir, f"rt_unsafe_man_{idx}")
            rc_man, data_man, _ = self._run_ram_boot_cli(
                [
                    "ram-boot",
                    "--image",
                    str(self.img_path),
                    "--sha256-manifest",
                    str(unsafe_path),
                    "--dry-run",
                ],
                rt_man,
            )
            self.assertEqual(rc_man, 1, msg=f"Expected exit 1 for unsafe manifest {unsafe_path}")
            self.assertEqual(data_man["status"], pkg.STATUS_FAIL)
            self.assertEqual(data_man["reason"], pkg.FAIL_UNSAFE_IMAGE_PATH)

        # Oversized .sha256 manifest (> 2 MiB) fails closed
        oversized_manifest = Path(self.tmpdir) / "oversized.sha256"
        oversized_manifest.write_bytes(b"#" * (pkg.DEFAULT_MAX_JSON_READ_BYTES + 1))
        with self.assertRaises(ValueError):
            ram_boot.load_expected_sha256_from_manifest(oversized_manifest, self.img_path.name)
        res_over_man = ram_boot.verify_image_sha256(
            self.img_path, manifest_path=oversized_manifest
        )
        self.assertEqual(res_over_man["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_over_man["reason"], pkg.FAIL_CHECKSUM_MISMATCH)

        # Image exceeding max_image_bytes fails closed
        res_over_img = ram_boot.verify_image_sha256(
            self.img_path,
            expected_sha256=self.img_sha256,
            max_image_bytes=len(self.img_bytes) - 1,
        )
        self.assertEqual(res_over_img["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_over_img["reason"], pkg.FAIL_UNSAFE_IMAGE_PATH)

        # Truly missing image & manifest still return STANDBY with exit code 0
        rt_miss_img = os.path.join(self.tmpdir, "rt_miss_img")
        rc_miss_img, data_miss_img, _ = self._run_ram_boot_cli(
            [
                "ram-boot",
                "--image",
                str(Path(self.tmpdir) / "truly_missing.img"),
                "--expected-sha256",
                self.img_sha256,
                "--dry-run",
            ],
            rt_miss_img,
        )
        self.assertEqual(rc_miss_img, 0)
        self.assertEqual(data_miss_img["status"], pkg.STATUS_STANDBY)
        self.assertEqual(data_miss_img["reason"], pkg.STANDBY_IMAGE_MISSING)

        rt_miss_man = os.path.join(self.tmpdir, "rt_miss_man")
        rc_miss_man, data_miss_man, _ = self._run_ram_boot_cli(
            [
                "ram-boot",
                "--image",
                str(self.img_path),
                "--sha256-manifest",
                str(Path(self.tmpdir) / "truly_missing.sha256"),
                "--dry-run",
            ],
            rt_miss_man,
        )
        self.assertEqual(rc_miss_man, 0)
        self.assertEqual(data_miss_man["status"], pkg.STATUS_STANDBY)
        self.assertEqual(data_miss_man["reason"], pkg.STANDBY_CHECKSUM_MISSING)

    def test_malformed_target_manifest_digest_fails_closed_via_unit_and_cli(self) -> None:
        corrupt_manifest = Path(self.tmpdir) / "corrupt.sha256"
        corrupt_manifest.write_text(
            f"# comment line\n\nnot-a-valid-sha256  {self.img_path.name}\n",
            encoding="utf-8",
        )

        with self.assertRaises(ValueError):
            ram_boot.load_expected_sha256_from_manifest(corrupt_manifest, self.img_path.name)

        mock_runner = mock.MagicMock()
        res_unit = ram_boot.run_ram_boot(
            image_path=self.img_path,
            manifest_path=corrupt_manifest,
            runner=mock_runner,
        )
        self.assertEqual(res_unit["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_unit["reason"], pkg.FAIL_CHECKSUM_MISMATCH)
        mock_runner.assert_not_called()

        runtime_root = os.path.join(self.tmpdir, "rt_corrupt_manifest")
        rc, data, entries = self._run_ram_boot_cli(
            [
                "ram-boot",
                "--image",
                str(self.img_path),
                "--sha256-manifest",
                str(corrupt_manifest),
                "--dry-run",
            ],
            runtime_root,
        )
        self.assertEqual(rc, 1)
        self.assertEqual(data["status"], pkg.STATUS_FAIL)
        self.assertEqual(data["reason"], pkg.FAIL_CHECKSUM_MISMATCH)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["status"], pkg.STATUS_FAIL)
        self.assertEqual(entries[0]["reason"], pkg.FAIL_CHECKSUM_MISMATCH)

        # Malformed entry for an unrelated filename must be ignored
        mixed_manifest = Path(self.tmpdir) / "mixed.sha256"
        mixed_manifest.write_text(
            f"bad-digest  unrelated image.img\n"
            f"{self.img_sha256}  *./{self.img_path.name}\n",
            encoding="utf-8",
        )
        loaded = ram_boot.load_expected_sha256_from_manifest(mixed_manifest, self.img_path.name)
        self.assertEqual(loaded, self.img_sha256)

        unrelated_only = Path(self.tmpdir) / "unrelated_bad.sha256"
        unrelated_only.write_text("bad-digest  other.img\n", encoding="utf-8")
        res_standby = ram_boot.verify_image_sha256(self.img_path, manifest_path=unrelated_only)
        self.assertEqual(res_standby["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_standby["reason"], pkg.STANDBY_CHECKSUM_MISSING)

    def test_spaced_filename_in_manifest_verifies_and_malformed_fails_closed(self) -> None:
        spaced_img = Path(self.tmpdir) / "lk2nd msm8953 test build.img"
        spaced_img.write_bytes(self.img_bytes)

        manifest = Path(self.tmpdir) / "spaced.sha256"
        manifest.write_text(
            f"# spaced filename manifest\n\n"
            f"{self.img_sha256} *./nested dir/{spaced_img.name}\n",
            encoding="utf-8",
        )
        loaded = ram_boot.load_expected_sha256_from_manifest(manifest, spaced_img.name)
        self.assertEqual(loaded, self.img_sha256)

        runtime_root = os.path.join(self.tmpdir, "rt_spaced_manifest")
        rc, data, entries = self._run_ram_boot_cli(
            [
                "ram-boot",
                "--image",
                str(spaced_img),
                "--sha256-manifest",
                str(manifest),
                "--dry-run",
            ],
            runtime_root,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], pkg.STATUS_OK)
        self.assertEqual(data["reason"], "DRY_RUN_VERIFIED")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["status"], pkg.STATUS_OK)

        bad_spaced = Path(self.tmpdir) / "bad_spaced.sha256"
        bad_spaced.write_text(f"deadbeef  {spaced_img.name}\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            ram_boot.load_expected_sha256_from_manifest(bad_spaced, spaced_img.name)
        res_bad = ram_boot.verify_image_sha256(spaced_img, manifest_path=bad_spaced)
        self.assertEqual(res_bad["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_bad["reason"], pkg.FAIL_CHECKSUM_MISMATCH)

    def test_fastboot_devices_errors_fail_closed_with_details_via_unit_and_cli(self) -> None:
        def fake_nonzero(argv, **_kwargs):
            return subprocess.CompletedProcess(
                argv,
                127,
                stdout="partial-out\n",
                stderr="fastboot: error while loading shared libraries\n",
            )

        with mock.patch("shutil.which", return_value="/usr/bin/fastboot"):
            dev_res = ram_boot.detect_fastboot_devices(runner=fake_nonzero)
            boot_res = ram_boot.run_ram_boot(
                image_path=self.img_path,
                expected_sha256=self.img_sha256,
                runner=fake_nonzero,
            )

        self.assertEqual(dev_res["status"], pkg.STATUS_FAIL)
        self.assertEqual(dev_res["reason"], pkg.FAIL_FASTBOOT_ERROR)
        self.assertEqual(dev_res["returncode"], 127)
        self.assertEqual(dev_res["stdout"], "partial-out")
        self.assertIn("shared libraries", dev_res["stderr"])

        self.assertEqual(boot_res["status"], pkg.STATUS_FAIL)
        self.assertEqual(boot_res["reason"], pkg.FAIL_FASTBOOT_ERROR)
        self.assertFalse(boot_res["executed"])
        self.assertEqual(boot_res["returncode"], 127)
        self.assertEqual(boot_res["stdout"], "partial-out")
        self.assertIn("shared libraries", boot_res["stderr"])

        def fake_oserror(_argv, **_kwargs):
            raise OSError("exec format error")

        def fake_timeout(argv, **_kwargs):
            raise subprocess.TimeoutExpired(argv, timeout=5.0)

        with mock.patch("shutil.which", return_value="/usr/bin/fastboot"):
            oserr_res = ram_boot.detect_fastboot_devices(runner=fake_oserror)
            timeout_res = ram_boot.detect_fastboot_devices(runner=fake_timeout)
        self.assertEqual(oserr_res["status"], pkg.STATUS_FAIL)
        self.assertEqual(oserr_res["reason"], pkg.FAIL_FASTBOOT_ERROR)
        self.assertEqual(timeout_res["status"], pkg.STATUS_FAIL)
        self.assertEqual(timeout_res["reason"], pkg.FAIL_FASTBOOT_ERROR)

        # End-to-end CLI verification for both ram-boot and status with a failing fastboot binary
        fake_fb = Path(self.tmpdir) / "fake_fastboot_fail.sh"
        fake_fb.write_text(
            "#!/bin/sh\necho 'diag stdout'\necho 'usb permission denied' >&2\nexit 127\n",
            encoding="utf-8",
        )
        os.chmod(fake_fb, 0o755)

        rt_boot = os.path.join(self.tmpdir, "rt_fb_fail_boot")
        rc_boot, data_boot, entries_boot = self._run_ram_boot_cli(
            [
                "ram-boot",
                "--image",
                str(self.img_path),
                "--expected-sha256",
                self.img_sha256,
                "--fastboot-bin",
                str(fake_fb),
            ],
            rt_boot,
        )
        self.assertEqual(rc_boot, 1)
        self.assertEqual(data_boot["status"], pkg.STATUS_FAIL)
        self.assertEqual(data_boot["reason"], pkg.FAIL_FASTBOOT_ERROR)
        self.assertEqual(data_boot["ram_boot"]["returncode"], 127)
        self.assertEqual(data_boot["ram_boot"]["stdout"], "diag stdout")
        self.assertEqual(data_boot["ram_boot"]["stderr"], "usb permission denied")
        self.assertEqual(entries_boot[-1]["status"], pkg.STATUS_FAIL)
        self.assertEqual(entries_boot[-1]["reason"], pkg.FAIL_FASTBOOT_ERROR)

        rt_status = os.path.join(self.tmpdir, "rt_fb_fail_status")
        rc_status, data_status, entries_status = self._run_ram_boot_cli(
            ["status", "--fastboot-bin", str(fake_fb)],
            rt_status,
        )
        self.assertEqual(rc_status, 1)
        self.assertEqual(data_status["status"], pkg.STATUS_FAIL)
        self.assertEqual(data_status["reason"], pkg.FAIL_FASTBOOT_ERROR)
        self.assertEqual(data_status["fastboot"]["returncode"], 127)
        self.assertEqual(data_status["fastboot"]["stdout"], "diag stdout")
        self.assertEqual(data_status["fastboot"]["stderr"], "usb permission denied")
        self.assertEqual(entries_status[-1]["status"], pkg.STATUS_FAIL)
        self.assertEqual(entries_status[-1]["reason"], pkg.FAIL_FASTBOOT_ERROR)

        # Confirm zero attached devices on rc=0 still yields STANDBY and exit code 0 in status
        fake_fb_ok = Path(self.tmpdir) / "fake_fastboot_empty.sh"
        fake_fb_ok.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(fake_fb_ok, 0o755)
        rt_ok = os.path.join(self.tmpdir, "rt_fb_empty_status")
        rc_ok, data_ok, _ = self._run_ram_boot_cli(
            ["status", "--fastboot-bin", str(fake_fb_ok)],
            rt_ok,
        )
        self.assertEqual(rc_ok, 0)
        self.assertEqual(data_ok["status"], pkg.STATUS_STANDBY)
        self.assertEqual(data_ok["reason"], pkg.STANDBY_NO_DEVICE)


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

    def test_empty_qmi_containers_are_rejected(self) -> None:
        obs = {
            "qmi_fields": {
                "pci": [],
                "earfcn": {},
                "tac": (),
                "band": set(),
                "rsrp": [],
                "rsrq": {},
                "rssi": [],
            },
            "diag_frames": {"0xB0C0": 5, "0xB112": 10},
        }
        res = lte_parity_gate.evaluate_lte_parity(observation=obs)
        self.assertEqual(res["status"], pkg.STATUS_FAIL)
        self.assertEqual(res["verdict"], pkg.VERDICT_FAIL_QMI_FIELDS_INCOMPLETE)
        self.assertFalse(res["graduation_allowed"])
        self.assertEqual(
            set(res["missing_qmi_fields"]),
            {"pci", "earfcn", "band", "rsrp", "rsrq", "rssi", "tac|cell_id|enodeb"},
        )

    def test_non_finite_qmi_floats_are_rejected(self) -> None:
        obs = {
            "qmi_fields": {
                "pci": 208,
                "earfcn": 2000,
                "tac": 4321,
                "band": "B7",
                "rsrp": float("nan"),
                "rsrq": float("inf"),
                "rssi": float("-inf"),
            },
            "diag_frames": {"0xB0C0": 5, "0xB112": 10},
        }
        res = lte_parity_gate.evaluate_lte_parity(observation=obs)
        self.assertEqual(res["status"], pkg.STATUS_FAIL)
        self.assertEqual(res["verdict"], pkg.VERDICT_FAIL_QMI_FIELDS_INCOMPLETE)
        self.assertFalse(res["graduation_allowed"])
        self.assertEqual(set(res["missing_qmi_fields"]), {"rsrp", "rsrq", "rssi"})

    def test_numeric_zero_qmi_values_are_preserved(self) -> None:
        obs = {
            "qmi_fields": {
                "pci": 0,
                "earfcn": 0,
                "tac": 0,
                "band": "B1",
                "rsrp": -95.0,
                "rsrq": 0,
                "rssi": -68.0,
            },
            "diag_frames": {"0xB0C0": 1, "0xB112": 1},
        }
        res = lte_parity_gate.evaluate_lte_parity(observation=obs)
        self.assertEqual(res["status"], pkg.STATUS_OK)
        self.assertEqual(res["verdict"], pkg.VERDICT_PASS_QMI_AND_DIAG_PARITY)
        self.assertTrue(res["graduation_allowed"])
        self.assertEqual(res["missing_qmi_fields"], [])

    def test_boolean_qmi_values_are_rejected(self) -> None:
        obs = {
            "qmi_fields": {
                "pci": True,
                "earfcn": True,
                "tac": True,
                "cell_id": True,
                "enodeb": False,
                "band": True,
                "rsrp": True,
                "rsrq": False,
                "rssi": True,
            },
            "diag_frames": {"0xB0C0": 5, "0xB112": 10},
        }
        res = lte_parity_gate.evaluate_lte_parity(observation=obs)
        self.assertEqual(res["status"], pkg.STATUS_FAIL)
        self.assertEqual(res["verdict"], pkg.VERDICT_FAIL_QMI_FIELDS_INCOMPLETE)
        self.assertFalse(res["graduation_allowed"])
        self.assertEqual(
            set(res["missing_qmi_fields"]),
            {"pci", "earfcn", "band", "rsrp", "rsrq", "rssi", "tac|cell_id|enodeb"},
        )

    def test_placeholder_strings_and_non_empty_containers_are_rejected(self) -> None:
        for placeholder in ("N/A", "unknown", "TODO", "TBD"):
            obs = {
                "qmi_fields": {
                    "pci": placeholder,
                    "earfcn": placeholder,
                    "tac": placeholder,
                    "band": placeholder,
                    "rsrp": placeholder,
                    "rsrq": placeholder,
                    "rssi": placeholder,
                },
                "diag_frames": {"0xB0C0": 5, "0xB112": 10},
            }
            res = lte_parity_gate.evaluate_lte_parity(observation=obs)
            self.assertEqual(res["status"], pkg.STATUS_FAIL, msg=f"Placeholder {placeholder} passed")
            self.assertEqual(res["verdict"], pkg.VERDICT_FAIL_QMI_FIELDS_INCOMPLETE)
            self.assertFalse(res["graduation_allowed"])
            self.assertEqual(
                set(res["missing_qmi_fields"]),
                {"pci", "earfcn", "band", "rsrp", "rsrq", "rssi", "tac|cell_id|enodeb"},
            )

        container_obs = {
            "qmi_fields": {
                "pci": [208],
                "earfcn": {"value": 2000},
                "tac": (4321,),
                "cell_id": [12345],
                "enodeb": {"id": 100},
                "band": ["B7"],
                "rsrp": [-95],
                "rsrq": {"db": -10},
                "rssi": {-68},
            },
            "diag_frames": {"0xB0C0": 5, "0xB112": 10},
        }
        res_container = lte_parity_gate.evaluate_lte_parity(observation=container_obs)
        self.assertEqual(res_container["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_container["verdict"], pkg.VERDICT_FAIL_QMI_FIELDS_INCOMPLETE)
        self.assertFalse(res_container["graduation_allowed"])
        self.assertEqual(
            set(res_container["missing_qmi_fields"]),
            {"pci", "earfcn", "band", "rsrp", "rsrq", "rssi", "tac|cell_id|enodeb"},
        )

    def test_sentinel_and_out_of_range_qmi_numbers_are_rejected(self) -> None:
        base_qmi = {
            "pci": 208,
            "earfcn": 2000,
            "tac": 4321,
            "band": "B7",
            "rsrp": -95,
            "rsrq": -10,
            "rssi": -68,
        }
        diag = {"0xB0C0": 5, "0xB112": 10}
        invalid_cases = [
            ("pci", -1, "pci"),
            ("pci", 504, "pci"),
            ("pci", 2147483647, "pci"),
            ("pci", 208.0, "pci"),
            ("earfcn", -1, "earfcn"),
            ("earfcn", 262144, "earfcn"),
            ("earfcn", 2147483647, "earfcn"),
            ("earfcn", 2000.5, "earfcn"),
            ("tac", -1, "tac|cell_id|enodeb"),
            ("tac", 65536, "tac|cell_id|enodeb"),
            ("tac", 2147483647, "tac|cell_id|enodeb"),
            ("band", 0, "band"),
            ("band", -1, "band"),
            ("band", 257, "band"),
            ("band", 7.0, "band"),
            ("band", "B0", "band"),
            ("band", "B257", "band"),
            ("band", "LTE_BC0", "band"),
            ("band", "Band 257", "band"),
            ("band", "7", "band"),
            ("rsrp", 0, "rsrp"),
            ("rsrp", 0.0, "rsrp"),
            ("rsrp", 100, "rsrp"),
            ("rsrp", -141, "rsrp"),
            ("rsrp", -42, "rsrp"),
            ("rsrp", 2147483647, "rsrp"),
            ("rsrq", -35, "rsrq"),
            ("rsrq", 4, "rsrq"),
            ("rsrq", 100, "rsrq"),
            ("rsrq", 2147483647, "rsrq"),
            ("rssi", 0, "rssi"),
            ("rssi", 0.0, "rssi"),
            ("rssi", 100, "rssi"),
            ("rssi", -141, "rssi"),
            ("rssi", -19, "rssi"),
            ("rssi", 2147483647, "rssi"),
        ]
        for field, bad_val, expected_missing in invalid_cases:
            qmi = dict(base_qmi)
            qmi[field] = bad_val
            res = lte_parity_gate.evaluate_lte_parity(
                observation={"qmi_fields": qmi, "diag_frames": diag}
            )
            self.assertEqual(
                res["status"], pkg.STATUS_FAIL, msg=f"Expected FAIL for {field}={bad_val!r}"
            )
            self.assertEqual(res["verdict"], pkg.VERDICT_FAIL_QMI_FIELDS_INCOMPLETE)
            self.assertFalse(res["graduation_allowed"])
            self.assertEqual(
                res["missing_qmi_fields"],
                [expected_missing],
                msg=f"Unexpected missing_qmi_fields for {field}={bad_val!r}",
            )

        # Area identity alternatives cell_id and enodeb also enforce 3GPP integer bounds
        for area_field, bad_val in (
            ("cell_id", -1),
            ("cell_id", 268435456),
            ("cell_id", 100.0),
            ("enodeb", -1),
            ("enodeb", 1048576),
            ("enodeb", 100.0),
        ):
            qmi = {k: v for k, v in base_qmi.items() if k != "tac"}
            qmi[area_field] = bad_val
            res = lte_parity_gate.evaluate_lte_parity(
                observation={"qmi_fields": qmi, "diag_frames": diag}
            )
            self.assertEqual(res["status"], pkg.STATUS_FAIL)
            self.assertEqual(res["verdict"], pkg.VERDICT_FAIL_QMI_FIELDS_INCOMPLETE)
            self.assertEqual(res["missing_qmi_fields"], ["tac|cell_id|enodeb"])

    def test_valid_band_formats_and_3gpp_bounds_pass(self) -> None:
        diag = {"0xB0C0": 2, "0xB112": 4}
        for valid_band in ("B2", "B7", "LTE_BC2", "Band 7", "  b66  ", 1, 7, 256):
            obs = {
                "qmi_fields": {
                    "pci": 503,
                    "earfcn": 262143,
                    "enodeb": 1048575,
                    "band": valid_band,
                    "rsrp": -140.0,
                    "rsrq": -34.0,
                    "rssi": -140.0,
                },
                "diag_frames": diag,
            }
            res = lte_parity_gate.evaluate_lte_parity(observation=obs)
            self.assertEqual(res["status"], pkg.STATUS_OK, msg=f"Band {valid_band!r} failed")
            self.assertEqual(res["verdict"], pkg.VERDICT_PASS_QMI_AND_DIAG_PARITY)
            self.assertTrue(res["graduation_allowed"])
            self.assertEqual(res["missing_qmi_fields"], [])

        # Upper signal bounds and zero cell_id / enodeb also pass
        upper_obs = {
            "qmi_fields": {
                "pci": 0,
                "earfcn": 0,
                "cell_id": 0,
                "enodeb": 0,
                "band": "LTE_BC256",
                "rsrp": -43,
                "rsrq": 3,
                "rssi": -20,
            },
            "diag_frames": diag,
        }
        res_upper = lte_parity_gate.evaluate_lte_parity(observation=upper_obs)
        self.assertEqual(res_upper["status"], pkg.STATUS_OK)
        self.assertEqual(res_upper["verdict"], pkg.VERDICT_PASS_QMI_AND_DIAG_PARITY)
        self.assertTrue(res_upper["graduation_allowed"])
        self.assertEqual(res_upper["missing_qmi_fields"], [])

    def test_cli_parity_rejects_sentinel_and_placeholder_qmi_payloads(self) -> None:
        tmpdir = tempfile.mkdtemp(prefix="mainline_qmi_validation_cli_")
        try:
            obs_path = Path(tmpdir) / "sentinel_obs.json"
            obs_path.write_text(
                json.dumps(
                    {
                        "qmi_fields": {
                            "pci": -1,
                            "earfcn": 2147483647,
                            "tac": True,
                            "band": "N/A",
                            "rsrp": 0,
                            "rsrq": 100,
                            "rssi": "unknown",
                        },
                        "diag_frames": {"0xB0C0": 5, "0xB112": 10},
                    }
                ),
                encoding="utf-8",
            )
            runtime_root = os.path.join(tmpdir, "rt_qmi_val")
            env = {pkg.ENV_OPT_IN: "1", ENV_RUNTIME_ROOT: runtime_root}
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = probe.main(["parity", "--qmi-observation", str(obs_path)], env=env)
            self.assertEqual(rc, 1)
            data = json.loads(buf.getvalue())
            self.assertEqual(data["status"], pkg.STATUS_FAIL)
            self.assertEqual(data["reason"], pkg.VERDICT_FAIL_QMI_FIELDS_INCOMPLETE)
            self.assertFalse(data["parity"]["graduation_allowed"])
            self.assertEqual(
                set(data["parity"]["missing_qmi_fields"]),
                {"pci", "earfcn", "band", "rsrp", "rsrq", "rssi", "tac|cell_id|enodeb"},
            )
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_uppercase_and_duplicate_case_diag_frames_dicts_pass(self) -> None:
        base_qmi = {
            "pci": 208,
            "earfcn": 2000,
            "tac": 4321,
            "band": "B7",
            "rsrp": -92,
            "rsrq": -9,
            "rssi": -65,
        }
        for diag_frames in (
            {"0XB0C0": 14, "0XB112": 32},
            {" 0xb0c0 ": 1.5, " 0XB112 ": True},
            {"0xb0c0": 0, "0XB0C0": 3, "0xb112": False, "0XB112": True},
            [" 0xb0c0 ", " 0XB112 "],
        ):
            res = lte_parity_gate.evaluate_lte_parity(
                observation={"qmi_fields": base_qmi, "diag_frames": diag_frames}
            )
            self.assertEqual(res["status"], pkg.STATUS_OK, msg=f"Failed for {diag_frames}")
            self.assertEqual(res["verdict"], pkg.VERDICT_PASS_QMI_AND_DIAG_PARITY)
            self.assertTrue(res["graduation_allowed"])
            self.assertEqual(res["missing_diag_frames"], [])

    def test_non_finite_diag_frame_counts_are_rejected(self) -> None:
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
            "diag_frames": {"0XB0C0": float("inf"), "0XB112": float("nan")},
        }
        res = lte_parity_gate.evaluate_lte_parity(observation=obs)
        self.assertEqual(res["status"], pkg.STATUS_FAIL)
        self.assertEqual(res["verdict"], pkg.VERDICT_FAIL_DIAG_GAP_BLOCKING)
        self.assertFalse(res["graduation_allowed"])
        self.assertEqual(sorted(res["missing_diag_frames"]), ["0xB0C0", "0xB112"])

    def test_qmi_observation_loader_rejects_oversized_non_utf8_and_special_files(self) -> None:
        tmpdir = tempfile.mkdtemp(prefix="mainline_qmi_io_test_")
        try:
            oversized = Path(tmpdir) / "oversized_qmi.json"
            oversized.write_bytes(b" " * (pkg.DEFAULT_MAX_JSON_READ_BYTES + 1))
            with self.assertRaises(ValueError):
                lte_parity_gate.load_qmi_observation_file(oversized)

            non_utf8 = Path(tmpdir) / "non_utf8_qmi.json"
            non_utf8.write_bytes(b"\xff\xfe{}")
            with self.assertRaises(ValueError):
                lte_parity_gate.load_qmi_observation_file(non_utf8)

            valid_qmi = Path(tmpdir) / "valid_qmi.json"
            valid_qmi.write_text('{"qmi_fields": {}}', encoding="utf-8")
            sym_qmi = Path(tmpdir) / "sym_qmi.json"
            os.symlink(valid_qmi, sym_qmi)
            fifo_qmi = Path(tmpdir) / "qmi.fifo"
            os.mkfifo(fifo_qmi)
            dir_qmi = Path(tmpdir) / "qmi_dir"
            dir_qmi.mkdir()

            special_paths = [sym_qmi, fifo_qmi, dir_qmi]
            if os.path.exists("/dev/null"):
                special_paths.append(Path("/dev/null"))
            for sp in special_paths:
                with self.assertRaises(ValueError, msg=f"Expected ValueError for {sp}"):
                    lte_parity_gate.load_qmi_observation_file(sp)

            # End-to-end CLI returns structured FAIL and exit code 1 for oversized and FIFO
            runtime_root = os.path.join(tmpdir, "rt_qmi_io")
            env = {pkg.ENV_OPT_IN: "1", ENV_RUNTIME_ROOT: runtime_root}
            for bad_path in (oversized, non_utf8, fifo_qmi):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = probe.main(["parity", "--qmi-observation", str(bad_path)], env=env)
                self.assertEqual(rc, 1)
                data = json.loads(buf.getvalue())
                self.assertEqual(data["status"], pkg.STATUS_FAIL)
                self.assertEqual(data["reason"], pkg.FAIL_QMI_OBSERVATION_INVALID)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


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

    def test_dts_draft_includes_unverified_mpss_and_mpss_mem_nodes(self) -> None:
        dts_text = pkg.DTS_DRAFT_PATH.read_text(encoding="utf-8")
        self.assertIn("mpss_mem:", dts_text)
        self.assertIn("&mpss", dts_text)
        self.assertIn("memory-region = <&mpss_mem>;", dts_text)
        self.assertIn("UNVERIFIED: confirm mpss_mem", dts_text)
        res = artifacts.validate_dts_draft()
        self.assertTrue(res["valid"], msg=f"DTS validation errors: {res['errors']}")


class _FakeQrtrSocket:
    """In-memory fake AF_QIPCRTR datagram socket for offline unit tests."""

    def __init__(
        self,
        *,
        responses: list[bytes],
        local_node: int = 1,
        raise_timeout_on_empty: bool = True,
    ) -> None:
        self._responses = list(responses)
        self._local_node = local_node
        self._raise_timeout_on_empty = raise_timeout_on_empty
        self.sent: list[tuple[bytes, tuple[int, int]]] = []
        self.closed = False
        self.last_timeout: float | None = None

    def getsockname(self) -> tuple[int, int]:
        return (self._local_node, 10001)

    def settimeout(self, timeout: float) -> None:
        self.last_timeout = timeout

    def sendto(self, data: bytes, addr: tuple[int, int]) -> int:
        self.sent.append((data, addr))
        return len(data)

    def recvfrom(self, bufsize: int) -> tuple[bytes, tuple[int, int]]:
        if self._responses:
            pkt = self._responses.pop(0)
            return pkt[:bufsize], (0, 0)
        if self._raise_timeout_on_empty:
            raise TimeoutError("fake QRTR timeout")
        raise BlockingIOError("no packet")

    def close(self) -> None:
        self.closed = True


class _FakeDiagStream:
    """In-memory fake /dev/diag stream supporting chunked reads, writes, and timeouts."""

    def __init__(self, chunks: list[bytes | Exception]) -> None:
        self._chunks = list(chunks)
        self.written: list[bytes] = []

    def write(self, data: bytes) -> int:
        self.written.append(data)
        return len(data)

    def read(self, n: int) -> bytes:
        if not self._chunks:
            return b""
        item = self._chunks.pop(0)
        if isinstance(item, Exception):
            raise item
        if len(item) <= n:
            return item
        self._chunks.insert(0, item[n:])
        return item[:n]


def _build_diag_log_frame(log_code: int, body: bytes = b"\x01\x02\x03\x04") -> bytes:
    """Build a valid HDLC-framed DIAG_LOG_F (0x10) packet for testing."""
    inner_len = 12 + len(body)
    inner = struct.pack("<HHQ", inner_len, log_code, 0x1122334455667788) + body
    outer = struct.pack("<BBH", diag_hdlc.DIAG_LOG_F, 0, inner_len) + inner
    return diag_hdlc.hdlc_encode(outer)


def _build_nas_serving_system_resp(txn_id: int, *, tac: int = 12345, cell_id: int = 0x01234502) -> bytes:
    tlvs = {
        qrtr_qmi.QMI_TLV_RESULT: struct.pack("<HH", 0, 0),
        0x01: struct.pack("<BBBBBB", 1, 1, 1, 2, 1, 0x08),  # registered, LTE
        0x12: struct.pack("<HH", 310, 410),
        0x1D: struct.pack("<I", cell_id),
        0x24: struct.pack("<H", tac),
    }
    return qrtr_qmi.encode_qmi_sdu(
        qrtr_qmi.QMI_NAS_GET_SERVING_SYSTEM,
        txn_id,
        tlvs,
        flags=qrtr_qmi.QMI_SDU_FLAG_RESPONSE,
    )


def _build_nas_signal_info_resp(
    txn_id: int, *, rssi: int = -67, rsrq: int = -10, rsrp: int = -94, snr10: int = 145
) -> bytes:
    tlvs = {
        qrtr_qmi.QMI_TLV_RESULT: struct.pack("<HH", 0, 0),
        0x14: struct.pack("<bbhh", rssi, rsrq, rsrp, snr10),
    }
    return qrtr_qmi.encode_qmi_sdu(
        qrtr_qmi.QMI_NAS_GET_SIGNAL_INFO,
        txn_id,
        tlvs,
        flags=qrtr_qmi.QMI_SDU_FLAG_RESPONSE,
    )


def _build_nas_cell_location_resp(
    txn_id: int,
    *,
    pci: int = 208,
    earfcn: int = 3100,
    tac: int = 12345,
    cell_id: int = 0x01234502,
    ext_earfcn: int | None = None,
) -> bytes:
    header = struct.pack(
        "<B3sHIHHBBBB",
        0,
        b"\x13\x00\x14",
        tac,
        cell_id,
        0xFFFF if ext_earfcn is not None else earfcn,
        pci,
        5,
        2,
        2,
        2,
    )
    cell_entry = struct.pack("<Hhhhh", pci, -105, -945, -675, 20)
    tlv_13 = header + bytes([1]) + cell_entry
    tlvs: dict[int, bytes] = {
        qrtr_qmi.QMI_TLV_RESULT: struct.pack("<HH", 0, 0),
        0x13: tlv_13,
    }
    if ext_earfcn is not None:
        tlvs[0x1D] = struct.pack("<I", ext_earfcn)
    return qrtr_qmi.encode_qmi_sdu(
        qrtr_qmi.QMI_NAS_GET_CELL_LOCATION_INFO,
        txn_id,
        tlvs,
        flags=qrtr_qmi.QMI_SDU_FLAG_RESPONSE,
    )


class TestStatusFailClosedAndNativeCollectors(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="mainline_native_collectors_")
        self.runtime_root = os.path.join(self.tmpdir, "lab_runtime")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_status_mode_propagates_parity_fail_and_exit_code_1(self) -> None:
        env = {pkg.ENV_OPT_IN: "1", ENV_RUNTIME_ROOT: self.runtime_root}
        diag_gap_obs = Path(self.tmpdir) / "diag_gap.json"
        diag_gap_obs.write_text(
            json.dumps(
                {
                    "qmi_fields": {
                        "pci": 208,
                        "earfcn": 3100,
                        "tac": 12345,
                        "band": "B7",
                        "rsrp": -95,
                        "rsrq": -10,
                        "rssi": -68,
                    },
                    "diag_frames": {},
                }
            ),
            encoding="utf-8",
        )
        incomplete_obs = Path(self.tmpdir) / "incomplete.json"
        incomplete_obs.write_text(
            json.dumps({"qmi_fields": {"pci": 208}, "diag_frames": {}}),
            encoding="utf-8",
        )

        # Even on a workstation without fastboot (fb_res == STANDBY), failing parity must FAIL closed
        with mock.patch("shutil.which", return_value=None):
            res_gap = probe.execute_probe(
                "status",
                env=env,
                qmi_observation_path=str(diag_gap_obs),
            )
            self.assertEqual(res_gap["status"], pkg.STATUS_FAIL)
            self.assertEqual(res_gap["reason"], pkg.VERDICT_FAIL_DIAG_GAP_BLOCKING)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = probe.main(["status", "--qmi-observation", str(incomplete_obs)], env=env)
            self.assertEqual(rc, 1)
            cli_data = json.loads(buf.getvalue())
            self.assertEqual(cli_data["status"], pkg.STATUS_FAIL)
            self.assertEqual(cli_data["reason"], pkg.VERDICT_FAIL_QMI_FIELDS_INCOMPLETE)

        # Also when fastboot succeeds with an attached device, failing parity must NOT be masked as OK
        def fake_fb_attached(argv, **_kwargs):
            return subprocess.CompletedProcess(argv, 0, stdout="TBX704V123\tfastboot\n", stderr="")

        with mock.patch("shutil.which", return_value="/usr/bin/fastboot"):
            res_attached = probe.execute_probe(
                "status",
                env=env,
                qmi_observation_path=str(diag_gap_obs),
                runner=fake_fb_attached,
            )
        self.assertEqual(res_attached["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_attached["reason"], pkg.VERDICT_FAIL_DIAG_GAP_BLOCKING)

    def test_scan_local_lte_endpoints_detects_rpmsg_ipcrtr_remoteproc_and_qrtr(self) -> None:
        rpmsg_dir = Path(self.tmpdir) / "rpmsg"
        rproc_dir = Path(self.tmpdir) / "remoteproc"
        rpmsg_dir.mkdir()
        rproc_dir.mkdir()
        ipcrtr_node = rpmsg_dir / "4080000.remoteproc:glink-edge.IPCRTR.-1.-1"
        ipcrtr_node.mkdir()
        rproc_node = rproc_dir / "remoteproc0"
        rproc_node.mkdir()
        diag_file = Path(self.tmpdir) / "diag"
        diag_file.write_text("", encoding="utf-8")

        scan_msm = lte_parity_gate.scan_local_lte_endpoints(
            qmi_globs=(str(rpmsg_dir / "*IPCRTR*"),),
            rpmsg_globs=(str(rpmsg_dir / "*IPCRTR*"),),
            remoteproc_globs=(str(rproc_dir / "remoteproc*"),),
            diag_path=str(diag_file),
            qrtr_probe=lambda: (True, None),
        )
        self.assertTrue(scan_msm["qrtr_available"])
        self.assertIsNone(scan_msm["qrtr_error"])
        self.assertEqual(scan_msm["rpmsg_ipcrtr_endpoints"], [str(ipcrtr_node)])
        self.assertEqual(scan_msm["qmi_endpoints"], [str(ipcrtr_node)])
        self.assertEqual(scan_msm["remoteproc_nodes"], [str(rproc_node)])
        self.assertTrue(scan_msm["diag_present"])

        # Non-QRTR host with EAFNOSUPPORT
        def _raise_eafnosupport(_fam: int, _typ: int) -> None:
            raise OSError(errno.EAFNOSUPPORT, "Address family not supported by protocol")

        ok, err = qrtr_qmi.probe_qrtr_support(socket_factory=_raise_eafnosupport)
        self.assertFalse(ok)
        self.assertEqual(err, "EAFNOSUPPORT")

        scan_non_qrtr = lte_parity_gate.scan_local_lte_endpoints(
            qmi_globs=(str(Path(self.tmpdir) / "none*"),),
            rpmsg_globs=(str(Path(self.tmpdir) / "none*"),),
            remoteproc_globs=(str(Path(self.tmpdir) / "none*"),),
            diag_path=str(Path(self.tmpdir) / "missing_diag"),
            qrtr_probe=lambda: qrtr_qmi.probe_qrtr_support(socket_factory=_raise_eafnosupport),
        )
        self.assertFalse(scan_non_qrtr["qrtr_available"])
        self.assertEqual(scan_non_qrtr["qrtr_error"], "EAFNOSUPPORT")
        self.assertEqual(scan_non_qrtr["rpmsg_ipcrtr_endpoints"], [])
        self.assertFalse(scan_non_qrtr["diag_present"])

    def test_qrtr_service_lookup_and_qmi_nas_tlv_decoding(self) -> None:
        # Packet round-trips
        ctrl = qrtr_qmi.encode_qrtr_ctrl_pkt(
            qrtr_qmi.QRTR_TYPE_NEW_SERVER, service=qrtr_qmi.QMI_SVC_NAS, instance=1, node=7, port=19
        )
        self.assertEqual(
            qrtr_qmi.decode_qrtr_ctrl_pkt(ctrl),
            {"cmd": qrtr_qmi.QRTR_TYPE_NEW_SERVER, "service": 3, "instance": 1, "node": 7, "port": 19},
        )
        with self.assertRaises(ValueError):
            qrtr_qmi.decode_tlvs(b"\x01\x05\x00\xaa")  # truncated TLV

        sentinel = qrtr_qmi.encode_qrtr_ctrl_pkt(qrtr_qmi.QRTR_TYPE_NEW_SERVER, 0, 0, 0, 0)
        indication = qrtr_qmi.encode_qmi_sdu(
            qrtr_qmi.QMI_NAS_GET_SERVING_SYSTEM, 99, {}, flags=qrtr_qmi.QMI_SDU_FLAG_INDICATION
        )
        fake_sock = _FakeQrtrSocket(
            responses=[
                ctrl,
                sentinel,
                indication,  # should be skipped while waiting for txn_id=1 response
                _build_nas_serving_system_resp(1, tac=12345, cell_id=0x01234502),
                _build_nas_signal_info_resp(2, rssi=-67, rsrq=-10, rsrp=-94, snr10=145),
                _build_nas_cell_location_resp(3, pci=208, earfcn=3100, tac=12345, cell_id=0x01234502),
            ]
        )

        res = qrtr_qmi.collect_qmi_nas_serving_cell(
            timeout_s=0.5,
            socket_factory=lambda fam, typ: fake_sock,
        )
        self.assertEqual(res["status"], pkg.STATUS_OK)
        self.assertTrue(fake_sock.closed)
        self.assertEqual(res["nas_server"], {"instance": 1, "node": 7, "port": 19})
        fields = res["qmi_fields"]
        self.assertEqual(fields["pci"], 208)
        self.assertEqual(fields["earfcn"], 3100)
        self.assertEqual(fields["band"], "B7")
        self.assertEqual(fields["tac"], 12345)
        self.assertEqual(fields["cell_id"], 0x01234502)
        self.assertEqual(fields["enodeb"], 0x012345)
        self.assertEqual(fields["rsrp"], -94)
        self.assertEqual(fields["rsrq"], -10)
        self.assertEqual(fields["rssi"], -67)

        # Verify NEW_LOOKUP and DEL_LOOKUP were both sent to QRTR_PORT_CTRL
        ctrl_cmds = [
            qrtr_qmi.decode_qrtr_ctrl_pkt(pkt)["cmd"]
            for pkt, addr in fake_sock.sent
            if addr[1] == qrtr_qmi.QRTR_PORT_CTRL
        ]
        self.assertEqual(ctrl_cmds, [qrtr_qmi.QRTR_TYPE_NEW_LOOKUP, qrtr_qmi.QRTR_TYPE_DEL_LOOKUP])

        # Verify extended 32-bit EARFCN (Band 66) decoding
        ext_decoded = qrtr_qmi.decode_nas_cell_location_info(
            qrtr_qmi.decode_qmi_sdu(_build_nas_cell_location_resp(1, pci=111, ext_earfcn=66786))
        )
        self.assertEqual(ext_decoded["earfcn"], 66786)
        self.assertEqual(ext_decoded["band"], "B66")

    def test_qrtr_eafnosupport_no_server_and_timeout_degrade_to_standby(self) -> None:
        # 1. EAFNOSUPPORT -> STANDBY
        def _raise_eafnosupport(_fam: int, _typ: int) -> None:
            raise OSError(errno.EAFNOSUPPORT, "Address family not supported")

        res_unsup = qrtr_qmi.collect_qmi_nas_serving_cell(socket_factory=_raise_eafnosupport)
        self.assertEqual(res_unsup["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_unsup["reason"], qrtr_qmi.STANDBY_QRTR_UNSUPPORTED)
        self.assertFalse(res_unsup["qrtr_available"])
        self.assertEqual(res_unsup["qmi_fields"], {})

        # 2. No NAS server advertised -> STANDBY
        sentinel = qrtr_qmi.encode_qrtr_ctrl_pkt(qrtr_qmi.QRTR_TYPE_NEW_SERVER, 0, 0, 0, 0)
        sock_empty = _FakeQrtrSocket(responses=[sentinel])
        res_no_srv = qrtr_qmi.collect_qmi_nas_serving_cell(
            timeout_s=0.1, socket_factory=lambda _f, _t: sock_empty
        )
        self.assertEqual(res_no_srv["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_no_srv["reason"], qrtr_qmi.STANDBY_NO_QMI_NAS_SERVER)
        self.assertEqual(res_no_srv["qmi_fields"], {})

        # 3. Server advertised but stalls on QMI queries -> bounded timeout STANDBY
        ctrl = qrtr_qmi.encode_qrtr_ctrl_pkt(
            qrtr_qmi.QRTR_TYPE_NEW_SERVER, service=qrtr_qmi.QMI_SVC_NAS, instance=0, node=3, port=8
        )
        sock_stall = _FakeQrtrSocket(responses=[ctrl, sentinel])
        t0 = time.monotonic()
        res_timeout = qrtr_qmi.collect_qmi_nas_serving_cell(
            timeout_s=0.05, socket_factory=lambda _f, _t: sock_stall
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(res_timeout["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_timeout["reason"], qrtr_qmi.STANDBY_QRTR_TIMEOUT)
        self.assertLess(elapsed, 1.0)

    def test_diag_hdlc_unescaping_log_mask_and_frame_counting(self) -> None:
        # HDLC round-trip with 0x7E and 0x7D inside payload
        tricky_payload = bytes([0x10, 0x00, 0x7E, 0x7D, 0x20, 0x5E, 0x5D, 0xB0, 0xC0])
        encoded = diag_hdlc.hdlc_encode(tricky_payload)
        self.assertTrue(encoded.endswith(bytes([diag_hdlc.HDLC_FLAG])))
        # Inner bytes before trailing 0x7E must contain no raw 0x7E
        self.assertNotIn(diag_hdlc.HDLC_FLAG, encoded[:-1])
        self.assertEqual(diag_hdlc.hdlc_decode(encoded), tricky_payload)

        # Corrupt CRC and truncated escape rejected
        corrupted = bytearray(encoded)
        corrupted[1] ^= 0xFF
        with self.assertRaises(ValueError):
            diag_hdlc.hdlc_decode(bytes(corrupted))
        with self.assertRaises(ValueError):
            diag_hdlc.hdlc_decode(bytes([0x10, 0x7D]))

        # Log mask command encodes DIAG_LOG_CONFIG_F (0x73) SET_MASK (3) for equip 0xB
        mask_cmds = diag_hdlc.build_diag_log_mask_command((0xB0C0, 0xB112))
        self.assertEqual(len(mask_cmds), 1)
        unframed_cmd = diag_hdlc.hdlc_decode(mask_cmds[0])
        opcode, op, equip_id, num_items = struct.unpack_from("<B3xIII", unframed_cmd, 0)
        self.assertEqual(opcode, diag_hdlc.DIAG_LOG_CONFIG_F)
        self.assertEqual(op, diag_hdlc.LOG_CONFIG_SET_MASK_OP)
        self.assertEqual(equip_id, 0xB)
        self.assertEqual(num_items, 0x112 + 1)
        mask_bytes = unframed_cmd[16:]
        self.assertTrue(mask_bytes[0x0C0 // 8] & (1 << (0x0C0 % 8)))
        self.assertTrue(mask_bytes[0x112 // 8] & (1 << (0x112 % 8)))

        # Stream with 0xB0C0 (containing 0x7E/0x7D), 0xB112, unrelated 0xB0E2, and a bad CRC frame
        f_b0c0 = _build_diag_log_frame(0xB0C0, b"\x7e\x7d\xaa\xbb")
        f_b112_a = _build_diag_log_frame(0xB112, b"\x00\x01\x02")
        f_b112_b = _build_diag_log_frame(0xB112, b"\x03\x04\x05")
        f_other = _build_diag_log_frame(0xB0E2, b"\x99")
        f_bad_crc = b"\x10\x00\x01\x02\x03\x7e"

        # Test both raw HDLC stream (split mid-frame) and USER_SPACE_DATA_TYPE wrapped buffer
        wrapped_chunk = (
            struct.pack("<II", diag_hdlc.DIAG_USER_SPACE_DATA_TYPE, 2)
            + struct.pack("<I", len(f_b0c0))
            + f_b0c0
            + struct.pack("<I", len(f_b112_a))
            + f_b112_a
        )
        raw_tail = f_b112_b + f_other + f_bad_crc
        stream = _FakeDiagStream([wrapped_chunk, raw_tail[:7], raw_tail[7:]])

        res = diag_hdlc.collect_diag_log_counts(stream=stream, timeout_s=0.5)
        self.assertEqual(res["status"], pkg.STATUS_OK)
        self.assertEqual(res["diag_frames"], {"0xB0C0": 1, "0xB112": 2})
        self.assertEqual(res["other_log_frames"], 1)
        self.assertEqual(res["crc_errors"], 1)
        self.assertEqual(res["mask_commands_sent"], 1)
        self.assertEqual(len(stream.written), 1)

        # Timeout & byte-limit bounds
        stall_stream = _FakeDiagStream([TimeoutError("stalled")])
        res_to = diag_hdlc.collect_diag_log_counts(stream=stall_stream, timeout_s=0.1)
        self.assertEqual(res_to["status"], pkg.STATUS_OK)
        self.assertTrue(res_to["timed_out"])
        self.assertEqual(res_to["diag_frames"], {"0xB0C0": 0, "0xB112": 0})

        flood_stream = _FakeDiagStream([f_b0c0 * 50])
        res_cap = diag_hdlc.collect_diag_log_counts(stream=flood_stream, max_bytes=64, timeout_s=0.5)
        self.assertLessEqual(res_cap["total_bytes_read"], 64)

        # Missing /dev/diag degrades to STANDBY
        res_missing = diag_hdlc.collect_diag_log_counts(
            diag_path=os.path.join(self.tmpdir, "no_such_diag")
        )
        self.assertEqual(res_missing["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_missing["reason"], diag_hdlc.STANDBY_DIAG_DEVICE_MISSING)

    def test_evaluate_lte_parity_end_to_end_with_native_collectors(self) -> None:
        ctrl = qrtr_qmi.encode_qrtr_ctrl_pkt(
            qrtr_qmi.QRTR_TYPE_NEW_SERVER, service=qrtr_qmi.QMI_SVC_NAS, instance=0, node=1, port=5
        )
        sentinel = qrtr_qmi.encode_qrtr_ctrl_pkt(qrtr_qmi.QRTR_TYPE_NEW_SERVER, 0, 0, 0, 0)

        def _make_live_collector(with_diag: bool):
            def _collect():
                fake_sock = _FakeQrtrSocket(
                    responses=[
                        ctrl,
                        sentinel,
                        _build_nas_serving_system_resp(1),
                        _build_nas_signal_info_resp(2),
                        _build_nas_cell_location_resp(3),
                    ]
                )
                diag_stream = (
                    _FakeDiagStream([_build_diag_log_frame(0xB0C0) + _build_diag_log_frame(0xB112)])
                    if with_diag
                    else None
                )
                return lte_parity_gate.collect_live_lte_observation(
                    diag_path=os.path.join(self.tmpdir, "missing_diag"),
                    socket_factory=lambda _f, _t: fake_sock,
                    diag_stream=diag_stream,
                )

            return _collect

        res_pass = lte_parity_gate.evaluate_lte_parity(
            observation=None,
            endpoint_scan={"qmi_endpoints": [], "qrtr_available": True, "diag_present": True},
            live_collector=_make_live_collector(with_diag=True),
        )
        self.assertEqual(res_pass["status"], pkg.STATUS_OK)
        self.assertEqual(res_pass["verdict"], pkg.VERDICT_PASS_QMI_AND_DIAG_PARITY)
        self.assertTrue(res_pass["graduation_allowed"])

        res_gap = lte_parity_gate.evaluate_lte_parity(
            observation=None,
            endpoint_scan={"qmi_endpoints": [], "qrtr_available": True, "diag_present": False},
            live_collector=_make_live_collector(with_diag=False),
        )
        self.assertEqual(res_gap["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_gap["verdict"], pkg.VERDICT_FAIL_DIAG_GAP_BLOCKING)

        # EAFNOSUPPORT live collector -> STANDBY with zero fabricated telemetry
        def _eafnosupport_collector():
            def _raise(_f: int, _t: int) -> None:
                raise OSError(errno.EAFNOSUPPORT, "unsupported")

            return lte_parity_gate.collect_live_lte_observation(socket_factory=_raise)

        res_standby = lte_parity_gate.evaluate_lte_parity(
            observation=None,
            endpoint_scan={"qmi_endpoints": [], "qrtr_available": False, "qrtr_error": "EAFNOSUPPORT"},
            live_collector=_eafnosupport_collector,
        )
        self.assertEqual(res_standby["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_standby["reason"], pkg.STANDBY_NO_LIVE_QMI_OBSERVATION)


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, dt: float) -> None:
        self.sleeps.append(dt)
        self.now += max(dt, 0.0)


class TestTwoStageVerificationPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="mainline_verify_pipeline_")
        self.runtime_root = os.path.join(self.tmpdir, "lab_runtime")
        self.lk2nd_path = Path(self.tmpdir) / "lk2nd-msm8953.img"
        self.lk2nd_bytes = b"ANDROID!lk2nd-23.1-msm8953-stage1"
        self.lk2nd_path.write_bytes(self.lk2nd_bytes)
        self.lk2nd_sha256 = hashlib.sha256(self.lk2nd_bytes).hexdigest()

        self.kernel_path = Path(self.tmpdir) / "linux-7.3.0-boot.img"
        self.kernel_bytes = b"ANDROID!linux-7.3.0-msm8953-stage2"
        self.kernel_path.write_bytes(self.kernel_bytes)
        self.kernel_sha256 = hashlib.sha256(self.kernel_bytes).hexdigest()

        self.shared_manifest = Path(self.tmpdir) / "images.sha256"
        self.shared_manifest.write_text(
            f"{self.lk2nd_sha256}  {self.lk2nd_path.name}\n"
            f"{self.kernel_sha256}  {self.kernel_path.name}\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_ancestor_symlink_rejected_for_images_and_manifests_before_fastboot(self) -> None:
        real_dir = Path(self.tmpdir) / "real_dir"
        real_dir.mkdir()
        real_img = real_dir / "lk2nd-msm8953.img"
        real_img.write_bytes(self.lk2nd_bytes)
        real_manifest = real_dir / "images.sha256"
        real_manifest.write_text(f"{self.lk2nd_sha256}  {real_img.name}\n", encoding="utf-8")

        sym_parent = Path(self.tmpdir) / "sym_parent"
        os.symlink(real_dir, sym_parent)

        img_via_sym_parent = sym_parent / "lk2nd-msm8953.img"
        manifest_via_sym_parent = sym_parent / "images.sha256"

        mock_runner = mock.MagicMock()

        # Single-stage ram-boot rejects symlinked parent of image
        res_ram_img = ram_boot.run_ram_boot(
            image_path=img_via_sym_parent,
            expected_sha256=self.lk2nd_sha256,
            runner=mock_runner,
        )
        self.assertEqual(res_ram_img["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_ram_img["reason"], pkg.FAIL_UNSAFE_IMAGE_PATH)

        # Single-stage ram-boot rejects symlinked parent of manifest
        res_ram_man = ram_boot.run_ram_boot(
            image_path=real_img,
            manifest_path=manifest_via_sym_parent,
            runner=mock_runner,
        )
        self.assertEqual(res_ram_man["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_ram_man["reason"], pkg.FAIL_UNSAFE_IMAGE_PATH)

        # Two-stage pipeline rejects symlinked parent on stage-2 image before any fastboot call
        res_pipe = ram_boot.run_verify_mainline_pipeline(
            lk2nd_image_path=self.lk2nd_path,
            lk2nd_expected_sha256=self.lk2nd_sha256,
            kernel_image_path=img_via_sym_parent,
            kernel_expected_sha256=self.lk2nd_sha256,
            runner=mock_runner,
        )
        self.assertEqual(res_pipe["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_pipe["reason"], pkg.FAIL_UNSAFE_IMAGE_PATH)
        self.assertEqual(res_pipe["halted_stage"], "preflight")
        mock_runner.assert_not_called()

        # Path traversal through symlinked parent (sym_parent/../lk2nd-msm8953.img) is also rejected
        traversal_path = os.path.join(str(sym_parent), "..", self.lk2nd_path.name)
        res_trav = ram_boot.verify_image_sha256(
            traversal_path, expected_sha256=self.lk2nd_sha256
        )
        self.assertEqual(res_trav["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_trav["reason"], pkg.FAIL_UNSAFE_IMAGE_PATH)

    def test_missing_target_serial_returns_standby_before_fastboot_boot(self) -> None:
        calls: list[list[str]] = []

        def fake_other_device(argv, **_kwargs):
            calls.append(list(argv))
            return subprocess.CompletedProcess(
                argv, 0, stdout="other_serial_999\tfastboot\n", stderr=""
            )

        with mock.patch("shutil.which", return_value="/usr/bin/fastboot"):
            dev_res = ram_boot.detect_fastboot_devices(
                serial="29c95dba", runner=fake_other_device
            )
            self.assertEqual(dev_res["status"], pkg.STATUS_STANDBY)
            self.assertEqual(dev_res["reason"], pkg.STANDBY_NO_DEVICE)
            self.assertEqual(dev_res["devices"], [])

            ram_res = ram_boot.run_ram_boot(
                image_path=self.lk2nd_path,
                expected_sha256=self.lk2nd_sha256,
                serial="29c95dba",
                runner=fake_other_device,
            )
            self.assertEqual(ram_res["status"], pkg.STATUS_STANDBY)
            self.assertEqual(ram_res["reason"], pkg.STANDBY_NO_DEVICE)
            self.assertFalse(ram_res["executed"])

            pipe_res = ram_boot.run_verify_mainline_pipeline(
                lk2nd_image_path=self.lk2nd_path,
                lk2nd_expected_sha256=self.lk2nd_sha256,
                kernel_image_path=self.kernel_path,
                kernel_expected_sha256=self.kernel_sha256,
                serial="29c95dba",
                runner=fake_other_device,
            )
            self.assertEqual(pipe_res["status"], pkg.STATUS_STANDBY)
            self.assertEqual(pipe_res["reason"], pkg.STANDBY_NO_DEVICE)
            self.assertEqual(pipe_res["halted_stage"], "stage1_lk2nd")

        # Only 'fastboot devices' was invoked; zero 'fastboot boot' calls occurred
        self.assertTrue(all(c[1] == "devices" for c in calls))

    def test_stage2_checksum_mismatch_aborts_before_stage1_boots(self) -> None:
        mock_runner = mock.MagicMock()
        res = ram_boot.run_verify_mainline_pipeline(
            lk2nd_image_path=self.lk2nd_path,
            lk2nd_expected_sha256=self.lk2nd_sha256,
            kernel_image_path=self.kernel_path,
            kernel_expected_sha256="f" * 64,
            serial="29c95dba",
            runner=mock_runner,
        )
        self.assertEqual(res["status"], pkg.STATUS_FAIL)
        self.assertEqual(res["reason"], pkg.FAIL_CHECKSUM_MISMATCH)
        self.assertEqual(res["halted_stage"], "preflight")
        self.assertTrue(res["preflight"]["lk2nd"]["verified"])
        self.assertFalse(res["preflight"]["mainline_kernel"]["verified"])
        self.assertEqual(res["completed_stages"], [])
        mock_runner.assert_not_called()

    def test_dry_run_validates_both_images_and_commands_without_subprocess(self) -> None:
        mock_runner = mock.MagicMock()
        res = ram_boot.run_verify_mainline_pipeline(
            lk2nd_image_path=self.lk2nd_path,
            kernel_image_path=self.kernel_path,
            manifest_path=self.shared_manifest,
            serial="29c95dba",
            dry_run=True,
            runner=mock_runner,
        )
        self.assertEqual(res["status"], pkg.STATUS_OK)
        self.assertEqual(res["reason"], "DRY_RUN_VERIFIED")
        self.assertTrue(res["dry_run"])
        self.assertEqual(res["completed_stages"], ["preflight"])
        self.assertEqual(
            res["preflight"]["commands"]["stage1_boot"],
            ["fastboot", "-s", "29c95dba", "boot", str(self.lk2nd_path.resolve())],
        )
        self.assertEqual(
            res["preflight"]["commands"]["stage1_getvar"],
            ["fastboot", "-s", "29c95dba", "getvar", "version-bootloader"],
        )
        self.assertEqual(
            res["preflight"]["commands"]["stage2_boot"],
            ["fastboot", "-s", "29c95dba", "boot", str(self.kernel_path.resolve())],
        )
        mock_runner.assert_not_called()

    def test_validate_adb_argv_allows_only_readonly_probes(self) -> None:
        allowed = [
            ["adb", "devices"],
            ["adb", "devices", "-l"],
            ["adb", "-s", "29c95dba", "shell", "uname", "-r"],
            ["adb", "-s", "29c95dba", "shell", "dmesg"],
            ["adb", "shell", "getprop", "ro.lineage.version"],
            ["adb", "-s", "29c95dba", "shell", "pgrep", "-f", "deck_watchdog.sh"],
            ["adb", "-s", "29c95dba", "shell", "ls", "-l", "/dev/diag"],
            ["adb", "-s", "29c95dba", "shell", "ss", "-ltn"],
            ["adb", "-s", "29c95dba", "shell", "netstat", "-ltn"],
        ]
        for argv in allowed:
            ok, reason = ram_boot.validate_adb_argv(argv)
            self.assertTrue(ok, msg=f"Expected allow for {argv}, got {reason}")

        rejected = [
            ["adb", "push", "a", "/data/local/tmp/a"],
            ["adb", "install", "app.apk"],
            ["adb", "reboot", "bootloader"],
            ["adb", "root"],
            ["adb", "remount"],
            ["adb", "-s", "29c95dba", "shell", "rm", "-rf", "/data"],
            ["adb", "-s", "-bad", "devices"],
        ]
        for argv in rejected:
            ok, reason = ram_boot.validate_adb_argv(argv)
            self.assertFalse(ok, msg=f"Expected rejection for {argv}, got OK ({reason})")

    def test_full_state_machine_happy_path_with_fake_clock(self) -> None:
        clock = _FakeClock()
        calls: list[list[str]] = []
        state = {"fb_dev_calls": 0, "adb_dev_calls": 0, "getprop_calls": 0}

        def fake_runner(argv, **_kwargs):
            calls.append(list(argv))
            exe = os.path.basename(argv[0])
            if exe == "fastboot":
                if argv[1] == "devices":
                    state["fb_dev_calls"] += 1
                    # Call 1: initial pre-boot check -> online
                    # Call 2: first post-stage1 re-enum poll -> absent
                    # Call 3: second post-stage1 re-enum poll -> lk2nd online
                    if state["fb_dev_calls"] == 2:
                        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
                    return subprocess.CompletedProcess(
                        argv, 0, stdout="29c95dba\tfastboot\n", stderr=""
                    )
                if "boot" in argv:
                    return subprocess.CompletedProcess(
                        argv, 0, stdout="Booting... OKAY\n", stderr=""
                    )
                if "getvar" in argv:
                    return subprocess.CompletedProcess(
                        argv,
                        0,
                        stdout="",
                        stderr="version-bootloader: lk2nd-23.1-msm8953\nFinished.\n",
                    )
            if exe == "adb":
                if argv[1] == "devices":
                    state["adb_dev_calls"] += 1
                    # Miss once during Stage-2 boot before coming online
                    if state["adb_dev_calls"] == 1:
                        return subprocess.CompletedProcess(
                            argv, 0, stdout="List of devices attached\n\n", stderr=""
                        )
                    return subprocess.CompletedProcess(
                        argv,
                        0,
                        stdout="List of devices attached\n29c95dba\tdevice\n",
                        stderr="",
                    )
                if "shell" in argv:
                    shell_cmd = argv[argv.index("shell") + 1 :]
                    if shell_cmd == ["uname", "-r"]:
                        return subprocess.CompletedProcess(
                            argv, 0, stdout="7.3.0-msm8953-mainline\n", stderr=""
                        )
                    if shell_cmd == ["dmesg"]:
                        dmesg = (
                            "[    0.000000] Linux version 7.3.0-msm8953-mainline\n"
                            "[    1.100000] pm8953-pon: probed\n"
                            "[    1.250000] goodix-ts 3-005d: Goodix GT9110 probed\n"
                            "[    1.400000] msm_drm: bound dsi panel nt51021b\n"
                            "[    1.800000] wcn36xx: firmware loaded\n"
                        )
                        return subprocess.CompletedProcess(argv, 0, stdout=dmesg, stderr="")
                    if shell_cmd == ["getprop", "ro.lineage.version"]:
                        state["getprop_calls"] += 1
                        # First Stage-3 poll still sees mainline (empty prop); second sees 18.1
                        if state["getprop_calls"] == 1:
                            return subprocess.CompletedProcess(argv, 0, stdout="\n", stderr="")
                        return subprocess.CompletedProcess(
                            argv, 0, stdout="18.1-20261201-UNOFFICIAL-X704V\n", stderr=""
                        )
                    if shell_cmd == ["pgrep", "-f", "deck_watchdog.sh"]:
                        return subprocess.CompletedProcess(argv, 0, stdout="412\n", stderr="")
                    if shell_cmd == ["ls", "-l", "/dev/diag"]:
                        return subprocess.CompletedProcess(
                            argv, 0, stdout="crw-rw---- 1 system diag /dev/diag\n", stderr=""
                        )
                    if shell_cmd == ["ss", "-ltn"]:
                        # Simulate ss unavailable to also exercise netstat fallback
                        return subprocess.CompletedProcess(argv, 127, stdout="", stderr="ss: not found")
                    if shell_cmd == ["netstat", "-ltn"]:
                        return subprocess.CompletedProcess(
                            argv,
                            0,
                            stdout="tcp 0 0 127.0.0.1:8400 0.0.0.0:* LISTEN\n",
                            stderr="",
                        )
            raise AssertionError(f"Unexpected command: {argv}")

        def fake_which(name: str) -> str:
            return f"/usr/bin/{name}"

        with mock.patch("shutil.which", side_effect=fake_which):
            res = ram_boot.run_verify_mainline_pipeline(
                lk2nd_image_path=self.lk2nd_path,
                kernel_image_path=self.kernel_path,
                manifest_path=self.shared_manifest,
                serial="29c95dba",
                stage1_timeout_s=10.0,
                stage2_timeout_s=10.0,
                stage3_timeout_s=10.0,
                poll_interval_s=1.0,
                runner=fake_runner,
                clock=clock,
                sleep=clock.sleep,
            )

        self.assertEqual(res["status"], pkg.STATUS_OK)
        self.assertEqual(res["reason"], "MAINLINE_VERIFICATION_PASSED")
        self.assertIsNone(res["halted_stage"])
        self.assertEqual(
            res["completed_stages"],
            ["preflight", "stage1_lk2nd", "stage2_mainline_linux", "stage3_lineageos_rollback"],
        )

        s1 = res["stages"]["stage1_lk2nd"]
        self.assertEqual(s1["status"], pkg.STATUS_OK)
        self.assertTrue(s1["lk2nd_confirmed"])
        self.assertEqual(s1["reenumeration_attempts"], 2)
        self.assertIn("lk2nd-23.1", s1["banner"])

        s2 = res["stages"]["stage2_mainline_linux"]
        self.assertEqual(s2["status"], pkg.STATUS_OK)
        self.assertEqual(s2["transport"], "adb")
        self.assertEqual(s2["uname_r"], "7.3.0-msm8953-mainline")
        self.assertTrue(s2["kernel_version_ok"])
        self.assertEqual(s2["missing_subsystems"], [])
        self.assertTrue(all(s2["subsystem_checks"].values()))

        s3 = res["stages"]["stage3_lineageos_rollback"]
        self.assertEqual(s3["status"], pkg.STATUS_OK)
        self.assertEqual(s3["poll_attempts"], 2)
        self.assertIn("18.1", s3["lineageos_version"])
        self.assertEqual(s3["failed_checks"], [])
        self.assertTrue(all(s3["checks"].values()))

    def test_stage1_reenumeration_timeout_emits_partial_bundle(self) -> None:
        clock = _FakeClock()
        fb_calls = {"devices": 0}

        def fake_runner(argv, **_kwargs):
            if argv[1] == "devices":
                fb_calls["devices"] += 1
                if fb_calls["devices"] == 1:
                    return subprocess.CompletedProcess(
                        argv, 0, stdout="29c95dba\tfastboot\n", stderr=""
                    )
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout="OKAY\n", stderr="")

        with mock.patch("shutil.which", return_value="/usr/bin/fastboot"):
            res = ram_boot.run_verify_mainline_pipeline(
                lk2nd_image_path=self.lk2nd_path,
                lk2nd_expected_sha256=self.lk2nd_sha256,
                kernel_image_path=self.kernel_path,
                kernel_expected_sha256=self.kernel_sha256,
                serial="29c95dba",
                stage1_timeout_s=3.0,
                poll_interval_s=1.0,
                runner=fake_runner,
                clock=clock,
                sleep=clock.sleep,
            )

        self.assertEqual(res["status"], pkg.STATUS_FAIL)
        self.assertEqual(res["reason"], pkg.FAIL_STAGE1_REENUM_TIMEOUT)
        self.assertEqual(res["halted_stage"], "stage1_lk2nd")
        self.assertEqual(res["completed_stages"], ["preflight"])
        self.assertEqual(res["stages"]["stage1_lk2nd"]["reason"], pkg.FAIL_STAGE1_REENUM_TIMEOUT)
        self.assertEqual(
            res["stages"]["stage2_mainline_linux"]["reason"], pkg.STANDBY_PRIOR_STAGE_HALTED
        )
        self.assertEqual(
            res["stages"]["stage3_lineageos_rollback"]["reason"], pkg.STANDBY_PRIOR_STAGE_HALTED
        )

    def test_stage2_capture_timeout_and_missing_adb_preserve_stage1(self) -> None:
        def fb_and_empty_adb(argv, **_kwargs):
            exe = os.path.basename(argv[0])
            if exe == "fastboot":
                if argv[1] == "devices":
                    return subprocess.CompletedProcess(
                        argv, 0, stdout="29c95dba\tfastboot\n", stderr=""
                    )
                if "getvar" in argv:
                    return subprocess.CompletedProcess(
                        argv, 0, stdout="", stderr="version-bootloader: lk2nd-23.1\n"
                    )
                return subprocess.CompletedProcess(argv, 0, stdout="OKAY\n", stderr="")
            # adb devices never sees device
            return subprocess.CompletedProcess(
                argv, 0, stdout="List of devices attached\n", stderr=""
            )

        clock = _FakeClock()
        with mock.patch("shutil.which", side_effect=lambda b: f"/usr/bin/{b}"):
            res_timeout = ram_boot.run_verify_mainline_pipeline(
                lk2nd_image_path=self.lk2nd_path,
                lk2nd_expected_sha256=self.lk2nd_sha256,
                kernel_image_path=self.kernel_path,
                kernel_expected_sha256=self.kernel_sha256,
                serial="29c95dba",
                stage1_timeout_s=5.0,
                stage2_timeout_s=3.0,
                poll_interval_s=1.0,
                runner=fb_and_empty_adb,
                clock=clock,
                sleep=clock.sleep,
            )

        self.assertEqual(res_timeout["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_timeout["reason"], pkg.FAIL_STAGE2_CAPTURE_TIMEOUT)
        self.assertEqual(res_timeout["halted_stage"], "stage2_mainline_linux")
        self.assertEqual(res_timeout["completed_stages"], ["preflight", "stage1_lk2nd"])
        self.assertEqual(res_timeout["stages"]["stage1_lk2nd"]["status"], pkg.STATUS_OK)
        self.assertEqual(
            res_timeout["stages"]["stage3_lineageos_rollback"]["reason"],
            pkg.STANDBY_PRIOR_STAGE_HALTED,
        )

        # Missing adb binary yields STANDBY_ADB_MISSING without fabricating logs
        with mock.patch(
            "shutil.which",
            side_effect=lambda b: "/usr/bin/fastboot" if b == "fastboot" else None,
        ):
            res_no_adb = ram_boot.run_verify_mainline_pipeline(
                lk2nd_image_path=self.lk2nd_path,
                lk2nd_expected_sha256=self.lk2nd_sha256,
                kernel_image_path=self.kernel_path,
                kernel_expected_sha256=self.kernel_sha256,
                serial="29c95dba",
                runner=fb_and_empty_adb,
                clock=_FakeClock(),
                sleep=lambda _dt: None,
            )
        self.assertEqual(res_no_adb["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_no_adb["reason"], pkg.STANDBY_ADB_MISSING)
        self.assertEqual(res_no_adb["halted_stage"], "stage2_mainline_linux")
        self.assertEqual(res_no_adb["stages"]["stage1_lk2nd"]["status"], pkg.STATUS_OK)

    def test_stage3_rollback_timeout_preserves_stages_1_and_2(self) -> None:
        clock = _FakeClock()

        def runner_stage3_timeout(argv, **_kwargs):
            exe = os.path.basename(argv[0])
            if exe == "fastboot":
                if argv[1] == "devices":
                    return subprocess.CompletedProcess(
                        argv, 0, stdout="29c95dba\tfastboot\n", stderr=""
                    )
                if "getvar" in argv:
                    return subprocess.CompletedProcess(
                        argv, 0, stdout="", stderr="version-bootloader: lk2nd-23.1\n"
                    )
                return subprocess.CompletedProcess(argv, 0, stdout="OKAY\n", stderr="")
            if exe == "adb":
                if argv[1] == "devices":
                    return subprocess.CompletedProcess(
                        argv, 0, stdout="List of devices attached\n29c95dba\tdevice\n", stderr=""
                    )
                shell_cmd = argv[argv.index("shell") + 1 :]
                if shell_cmd == ["uname", "-r"]:
                    return subprocess.CompletedProcess(argv, 0, stdout="7.3.0-mainline\n", stderr="")
                if shell_cmd == ["dmesg"]:
                    return subprocess.CompletedProcess(
                        argv, 0, stdout="pm8953 goodix msm wcn36xx\n", stderr=""
                    )
                if shell_cmd == ["getprop", "ro.lineage.version"]:
                    # Device never returns to LineageOS 18.1
                    return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            raise AssertionError(f"Unexpected command: {argv}")

        with mock.patch("shutil.which", side_effect=lambda b: f"/usr/bin/{b}"):
            res = ram_boot.run_verify_mainline_pipeline(
                lk2nd_image_path=self.lk2nd_path,
                lk2nd_expected_sha256=self.lk2nd_sha256,
                kernel_image_path=self.kernel_path,
                kernel_expected_sha256=self.kernel_sha256,
                serial="29c95dba",
                stage3_timeout_s=3.0,
                poll_interval_s=1.0,
                runner=runner_stage3_timeout,
                clock=clock,
                sleep=clock.sleep,
            )

        self.assertEqual(res["status"], pkg.STATUS_FAIL)
        self.assertEqual(res["reason"], pkg.FAIL_STAGE3_ROLLBACK_TIMEOUT)
        self.assertEqual(res["halted_stage"], "stage3_lineageos_rollback")
        self.assertEqual(
            res["completed_stages"], ["preflight", "stage1_lk2nd", "stage2_mainline_linux"]
        )
        self.assertEqual(res["stages"]["stage1_lk2nd"]["status"], pkg.STATUS_OK)
        self.assertEqual(res["stages"]["stage2_mainline_linux"]["status"], pkg.STATUS_OK)

    def test_stage2_serial_console_capture_and_dmesg_cap(self) -> None:
        clock = _FakeClock()

        def fb_only_runner(argv, **_kwargs):
            if argv[1] == "devices":
                return subprocess.CompletedProcess(argv, 0, stdout="29c95dba\tfastboot\n", stderr="")
            if "getvar" in argv:
                return subprocess.CompletedProcess(
                    argv, 0, stdout="", stderr="version-bootloader: lk2nd-23.1\n"
                )
            return subprocess.CompletedProcess(argv, 0, stdout="OKAY\n", stderr="")

        serial_payload = (
            b"[0.0] Linux version 7.3.0-mainline pm8953 goodix msm wcn36xx\n"
            + (b"X" * 512)
        )

        with mock.patch(
            "shutil.which",
            side_effect=lambda b: "/usr/bin/fastboot" if b == "fastboot" else None,
        ):
            res = ram_boot.run_verify_mainline_pipeline(
                lk2nd_image_path=self.lk2nd_path,
                lk2nd_expected_sha256=self.lk2nd_sha256,
                kernel_image_path=self.kernel_path,
                kernel_expected_sha256=self.kernel_sha256,
                serial="29c95dba",
                serial_console_path="/dev/ttyUSB0",
                serial_reader=lambda _p, max_b: serial_payload[:max_b],
                max_dmesg_bytes=128,
                runner=fb_only_runner,
                clock=clock,
                sleep=clock.sleep,
            )

        # Stage 2 succeeds via serial console with bounded capture, then Stage 3 enters STANDBY_ADB_MISSING
        self.assertEqual(res["stages"]["stage1_lk2nd"]["status"], pkg.STATUS_OK)
        s2 = res["stages"]["stage2_mainline_linux"]
        self.assertEqual(s2["status"], pkg.STATUS_OK)
        self.assertEqual(s2["transport"], "serial_console")
        self.assertLessEqual(s2["dmesg_bytes"], 128)
        self.assertEqual(res["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res["reason"], pkg.STANDBY_ADB_MISSING)
        self.assertEqual(res["halted_stage"], "stage3_lineageos_rollback")

    def test_cli_verify_mainline_opt_in_dry_run_and_bundle_write(self) -> None:
        # Without opt-in -> STANDBY with zero side effects
        buf_no = io.StringIO()
        with redirect_stdout(buf_no):
            rc_no = probe.main(
                ["verify-mainline", "--dry-run"],
                env={ENV_RUNTIME_ROOT: self.runtime_root},
            )
        self.assertEqual(rc_no, 0)
        data_no = json.loads(buf_no.getvalue())
        self.assertEqual(data_no["status"], pkg.STATUS_STANDBY)
        self.assertEqual(data_no["reason"], pkg.STANDBY_OPT_IN_REQUIRED)
        self.assertFalse(os.path.exists(self.runtime_root))

        # With opt-in, --dry-run, and explicit --bundle-out
        bundle_out = Path(self.tmpdir) / "bundle.json"
        env = {pkg.ENV_OPT_IN: "1", ENV_RUNTIME_ROOT: self.runtime_root}
        buf_ok = io.StringIO()
        with redirect_stdout(buf_ok):
            rc_ok = probe.main(
                [
                    "verify-mainline",
                    "--lk2nd-image",
                    str(self.lk2nd_path),
                    "--kernel-image",
                    str(self.kernel_path),
                    "--sha256-manifest",
                    str(self.shared_manifest),
                    "--serial",
                    "29c95dba",
                    "--bundle-out",
                    str(bundle_out),
                    "--dry-run",
                ],
                env=env,
            )
        self.assertEqual(rc_ok, 0)
        data_ok = json.loads(buf_ok.getvalue())
        self.assertEqual(data_ok["status"], pkg.STATUS_OK)
        self.assertEqual(data_ok["reason"], "DRY_RUN_VERIFIED")
        self.assertTrue(bundle_out.is_file())
        written_bundle = json.loads(bundle_out.read_text(encoding="utf-8"))
        self.assertEqual(written_bundle["pipeline"], "verify-mainline")
        self.assertEqual(written_bundle["reason"], "DRY_RUN_VERIFIED")

        # Symlinked parent on --bundle-out fails closed
        real_out_dir = Path(self.tmpdir) / "real_out"
        real_out_dir.mkdir()
        sym_out_dir = Path(self.tmpdir) / "sym_out"
        os.symlink(real_out_dir, sym_out_dir)
        buf_sym = io.StringIO()
        with redirect_stdout(buf_sym):
            rc_sym = probe.main(
                [
                    "verify-mainline",
                    "--lk2nd-image",
                    str(self.lk2nd_path),
                    "--kernel-image",
                    str(self.kernel_path),
                    "--sha256-manifest",
                    str(self.shared_manifest),
                    "--bundle-out",
                    str(sym_out_dir / "bundle.json"),
                    "--dry-run",
                ],
                env=env,
            )
        self.assertEqual(rc_sym, 1)
        data_sym = json.loads(buf_sym.getvalue())
        self.assertEqual(data_sym["status"], pkg.STATUS_FAIL)
        self.assertEqual(data_sym["reason"], pkg.FAIL_BUNDLE_WRITE_ERROR)

    def test_banner_missing_signal_incomplete_and_rollback_unhealthy_paths(self) -> None:
        # 1. Stage-1 getvar succeeds without 'lk2nd' banner -> FAIL_LK2ND_BANNER_MISSING
        def runner_no_banner(argv, **_kwargs):
            if argv[1] == "devices":
                return subprocess.CompletedProcess(argv, 0, stdout="29c95dba\tfastboot\n", stderr="")
            if "getvar" in argv:
                return subprocess.CompletedProcess(
                    argv, 0, stdout="", stderr="version-bootloader: stock-aboot-1.0\n"
                )
            return subprocess.CompletedProcess(argv, 0, stdout="OKAY\n", stderr="")

        with mock.patch("shutil.which", return_value="/usr/bin/fastboot"):
            res_nb = ram_boot.run_verify_mainline_pipeline(
                lk2nd_image_path=self.lk2nd_path,
                lk2nd_expected_sha256=self.lk2nd_sha256,
                kernel_image_path=self.kernel_path,
                kernel_expected_sha256=self.kernel_sha256,
                serial="29c95dba",
                runner=runner_no_banner,
                clock=_FakeClock(),
                sleep=lambda _dt: None,
            )
        self.assertEqual(res_nb["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_nb["reason"], pkg.FAIL_LK2ND_BANNER_MISSING)
        self.assertEqual(res_nb["halted_stage"], "stage1_lk2nd")

        # 2. Stage-2 missing wcn36xx in dmesg -> FAIL_STAGE2_SIGNAL_INCOMPLETE
        def runner_incomplete_s2(argv, **_kwargs):
            exe = os.path.basename(argv[0])
            if exe == "fastboot":
                if argv[1] == "devices":
                    return subprocess.CompletedProcess(argv, 0, stdout="29c95dba\tfastboot\n", stderr="")
                if "getvar" in argv:
                    return subprocess.CompletedProcess(
                        argv, 0, stdout="", stderr="version-bootloader: lk2nd-23.1\n"
                    )
                return subprocess.CompletedProcess(argv, 0, stdout="OKAY\n", stderr="")
            if argv[1] == "devices":
                return subprocess.CompletedProcess(
                    argv, 0, stdout="List of devices attached\n29c95dba\tdevice\n", stderr=""
                )
            shell_cmd = argv[argv.index("shell") + 1 :]
            if shell_cmd == ["uname", "-r"]:
                return subprocess.CompletedProcess(argv, 0, stdout="7.3.0-mainline\n", stderr="")
            if shell_cmd == ["dmesg"]:
                return subprocess.CompletedProcess(argv, 0, stdout="pm8953 goodix msm\n", stderr="")
            raise AssertionError(f"Unexpected command: {argv}")

        with mock.patch("shutil.which", side_effect=lambda b: f"/usr/bin/{b}"):
            res_inc = ram_boot.run_verify_mainline_pipeline(
                lk2nd_image_path=self.lk2nd_path,
                lk2nd_expected_sha256=self.lk2nd_sha256,
                kernel_image_path=self.kernel_path,
                kernel_expected_sha256=self.kernel_sha256,
                serial="29c95dba",
                runner=runner_incomplete_s2,
                clock=_FakeClock(),
                sleep=lambda _dt: None,
            )
        self.assertEqual(res_inc["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_inc["reason"], pkg.FAIL_STAGE2_SIGNAL_INCOMPLETE)
        self.assertEqual(
            res_inc["stages"]["stage2_mainline_linux"]["missing_subsystems"], ["wcn36xx"]
        )

        # 3. Stage-3 unhealthy (:8400 missing) via execute_probe writes default verification_bundle.json
        def runner_unhealthy_s3(argv, **_kwargs):
            exe = os.path.basename(argv[0])
            if exe == "fastboot":
                if argv[1] == "devices":
                    return subprocess.CompletedProcess(argv, 0, stdout="29c95dba\tfastboot\n", stderr="")
                if "getvar" in argv:
                    return subprocess.CompletedProcess(
                        argv, 0, stdout="", stderr="version-bootloader: lk2nd-23.1\n"
                    )
                return subprocess.CompletedProcess(argv, 0, stdout="OKAY\n", stderr="")
            if argv[1] == "devices":
                return subprocess.CompletedProcess(
                    argv, 0, stdout="List of devices attached\n29c95dba\tdevice\n", stderr=""
                )
            shell_cmd = argv[argv.index("shell") + 1 :]
            if shell_cmd == ["uname", "-r"]:
                return subprocess.CompletedProcess(argv, 0, stdout="7.3.0-mainline\n", stderr="")
            if shell_cmd == ["dmesg"]:
                return subprocess.CompletedProcess(
                    argv, 0, stdout="pm8953 goodix msm wcn36xx\n", stderr=""
                )
            if shell_cmd == ["getprop", "ro.lineage.version"]:
                return subprocess.CompletedProcess(argv, 0, stdout="18.1-20261201\n", stderr="")
            if shell_cmd == ["pgrep", "-f", "deck_watchdog.sh"]:
                return subprocess.CompletedProcess(argv, 0, stdout="512\n", stderr="")
            if shell_cmd == ["ls", "-l", "/dev/diag"]:
                return subprocess.CompletedProcess(argv, 0, stdout="crw-rw---- /dev/diag\n", stderr="")
            if shell_cmd == ["ss", "-ltn"]:
                return subprocess.CompletedProcess(argv, 0, stdout="LISTEN 0 128 127.0.0.1:9999\n", stderr="")
            raise AssertionError(f"Unexpected command: {argv}")

        env = {pkg.ENV_OPT_IN: "1", ENV_RUNTIME_ROOT: self.runtime_root}
        with mock.patch("shutil.which", side_effect=lambda b: f"/usr/bin/{b}"):
            res_s3 = probe.execute_probe(
                "verify-mainline",
                env=env,
                lk2nd_image_path=str(self.lk2nd_path),
                lk2nd_expected_sha256=self.lk2nd_sha256,
                kernel_image_path=str(self.kernel_path),
                kernel_expected_sha256=self.kernel_sha256,
                serial="29c95dba",
                runner=runner_unhealthy_s3,
                clock=_FakeClock(),
                sleep=lambda _dt: None,
            )
        self.assertEqual(res_s3["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_s3["reason"], pkg.FAIL_STAGE3_ROLLBACK_UNHEALTHY)
        self.assertEqual(
            res_s3["verification_bundle"]["stages"]["stage3_lineageos_rollback"]["failed_checks"],
            ["port_8400"],
        )
        default_bundle = Path(self.runtime_root) / pkg.MODULE_NAME / "verification_bundle.json"
        self.assertTrue(default_bundle.is_file())
        saved = json.loads(default_bundle.read_text(encoding="utf-8"))
        self.assertEqual(saved["reason"], pkg.FAIL_STAGE3_ROLLBACK_UNHEALTHY)
        self.assertEqual(saved["stages"]["stage1_lk2nd"]["status"], pkg.STATUS_OK)
        self.assertEqual(saved["stages"]["stage2_mainline_linux"]["status"], pkg.STATUS_OK)


if __name__ == "__main__":
    unittest.main()
