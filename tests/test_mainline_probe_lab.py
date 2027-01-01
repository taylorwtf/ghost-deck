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
    live_capture,
    lte_parity_gate,
    probe,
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


SAMPLE_DOWNSTREAM_NT51021B_DTS = """/dts-v1/;

/ {
    model = "Lenovo Tab 4 10 Plus (TB-X704V)";
    soc {
        qcom,mdss_dsi_nt51021b_wuxga_video {
            compatible = "qcom,mdss-dsi-panel";
            qcom,mdss-dsi-panel-name = "nt51021b wuxga video mode dsi panel";
            qcom,mdss-dsi-panel-type = "dsi_video_mode";
            qcom,mdss-dsi-panel-framerate = <60>;
            qcom,mdss-dsi-panel-width = <1920>;
            qcom,mdss-dsi-panel-height = <1200>;
            qcom,mdss-dsi-h-front-porch = <80>;
            qcom,mdss-dsi-h-back-porch = <48>;
            qcom,mdss-dsi-h-pulse-width = <32>;
            qcom,mdss-dsi-v-front-porch = <10>;
            qcom,mdss-dsi-v-back-porch = <14>;
            qcom,mdss-dsi-v-pulse-width = <6>;
            qcom,mdss-dsi-panel-clockrate = <154000000>;
            qcom,mdss-pan-physical-width-dimension = <217>;
            qcom,mdss-pan-physical-height-dimension = <136>;
            qcom,mdss-dsi-bpp = <24>;
            qcom,mdss-dsi-traffic-mode = "burst_mode";
            qcom,mdss-dsi-lane-0-state;
            qcom,mdss-dsi-lane-1-state;
            qcom,mdss-dsi-lane-2-state;
            qcom,mdss-dsi-lane-3-state;
            qcom,mdss-dsi-on-command = [
                15 01 00 00 00 00 02 83 00
                05 01 00 00 78 00 02 11 00
                05 01 00 00 14 00 02 29 00
            ];
            qcom,mdss-dsi-off-command = [
                05 01 00 00 14 00 02 28 00
                05 01 00 00 78 00 02 10 00
            ];
            qcom,mdss-dsi-reset-sequence = <1 10>, <0 10>, <1 20>;
            qcom,platform-reset-gpio = <&tlmm 61 0>;
            qcom,platform-bklight-en-gpio = <&tlmm 93 0>;
            qcom,platform-vsp-gpio = <&tlmm 94 0>;
            qcom,platform-vsn-gpio = <&tlmm 95 0>;
            vddio-supply = <&pm8953_l6>;
            vsp-supply = <&reg_lcd_vsp>;
        };
    };
};
"""


class TestDtbIngestParser(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="mainline_dtb_ingest_test_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_parses_full_downstream_nt51021b_dts_with_provenance(self) -> None:
        dts_file = Path(self.tmpdir) / "tb_x704v_downstream.dts"
        dts_file.write_text(SAMPLE_DOWNSTREAM_NT51021B_DTS, encoding="utf-8")
        expected_sha = hashlib.sha256(
            SAMPLE_DOWNSTREAM_NT51021B_DTS.encode("utf-8")
        ).hexdigest()

        res = dtb_ingest.parse_downstream_dts_file(dts_file)
        self.assertEqual(res["status"], pkg.STATUS_OK)
        self.assertTrue(res["panel_found"])
        self.assertTrue(res["complete"])
        self.assertEqual(res["missing_fields"], [])
        self.assertEqual(res["panel_node"], "qcom,mdss_dsi_nt51021b_wuxga_video")
        self.assertEqual(res["physical"], {"width_mm": 217, "height_mm": 136})
        self.assertEqual(res["dsi"]["lanes"], 4)
        self.assertEqual(res["dsi"]["bpp"], 24)
        self.assertEqual(res["timings"]["hactive"], 1920)
        self.assertEqual(res["timings"]["vactive"], 1200)
        self.assertEqual(res["timings"]["hfront_porch"], 80)
        self.assertEqual(res["timings"]["hsync_len"], 32)
        self.assertEqual(res["timings"]["hback_porch"], 48)
        self.assertEqual(res["timings"]["vfront_porch"], 10)
        self.assertEqual(res["timings"]["vsync_len"], 6)
        self.assertEqual(res["timings"]["vback_porch"], 14)
        self.assertEqual(res["timings"]["clock_khz"], 154000)
        self.assertEqual(len(res["init_sequence"]["on_commands"]), 3)
        self.assertEqual(len(res["init_sequence"]["off_commands"]), 2)
        self.assertEqual(res["init_sequence"]["reset_sequence"], ["1 10", "0 10", "1 20"])
        self.assertEqual(res["gpios"]["reset"], "<&tlmm 61 0>")
        self.assertEqual(res["gpios"]["vsp_enable"], "<&tlmm 94 0>")
        self.assertEqual(res["gpios"]["vsn_enable"], "<&tlmm 95 0>")
        self.assertEqual(res["extraction_provenance"]["source_dtb_sha256"], expected_sha)

    def test_partial_dts_reports_missing_fields_without_fabricating_values(self) -> None:
        partial_dts = """/dts-v1/;
/ {
    qcom,mdss_dsi_nt51021b {
        qcom,mdss-dsi-panel-width = <1920>;
        qcom,mdss-dsi-panel-height = <1200>;
    };
};
"""
        res = dtb_ingest.parse_downstream_dts(partial_dts)
        self.assertEqual(res["status"], pkg.STATUS_OK)
        self.assertTrue(res["panel_found"])
        self.assertFalse(res["complete"])
        self.assertIsNone(res["timings"]["hfront_porch"])
        self.assertEqual(res["init_sequence"]["on_commands"], [])
        self.assertIn("timings.hfront_porch", res["missing_fields"])
        self.assertIn("init_sequence.on_commands", res["missing_fields"])
        self.assertIn("gpios.reset", res["missing_fields"])

    def test_missing_panel_node_and_unsafe_paths_fail_closed(self) -> None:
        res_empty = dtb_ingest.parse_downstream_dts("/dts-v1/; / { model = \"x\"; };")
        self.assertEqual(res_empty["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_empty["reason"], pkg.FAIL_DTB_PARSE_ERROR)
        self.assertFalse(res_empty["panel_found"])

        real_dts = Path(self.tmpdir) / "real.dts"
        real_dts.write_text(SAMPLE_DOWNSTREAM_NT51021B_DTS, encoding="utf-8")
        sym_dts = Path(self.tmpdir) / "sym.dts"
        os.symlink(real_dts, sym_dts)
        res_sym = dtb_ingest.parse_downstream_dts_file(sym_dts)
        self.assertEqual(res_sym["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_sym["reason"], pkg.FAIL_DTB_PARSE_ERROR)


class TestBootVerifyParsers(unittest.TestCase):
    def test_parse_lk2nd_banner_detects_valid_and_rejects_stock(self) -> None:
        lk2nd_out = """(bootloader) version-bootloader: lk2nd-23.1-msm8953
(bootloader) product: lenovo-tb-x704v
(bootloader) lk2nd:device: lenovo-tb-x704v
(bootloader) serialno: X704V1234
all: Done!!
"""
        ok_res = boot_verify.parse_lk2nd_banner(lk2nd_out)
        self.assertEqual(ok_res["status"], pkg.STATUS_OK)
        self.assertTrue(ok_res["verified"])
        self.assertTrue(ok_res["lk2nd_detected"])
        self.assertEqual(ok_res["version_bootloader"], "lk2nd-23.1-msm8953")
        self.assertEqual(ok_res["product"], "lenovo-tb-x704v")

        stock_out = """(bootloader) version-bootloader: TA-X704V-S000042
(bootloader) product: msm8953
"""
        fail_res = boot_verify.parse_lk2nd_banner(stock_out)
        self.assertEqual(fail_res["status"], pkg.STATUS_FAIL)
        self.assertEqual(fail_res["reason"], pkg.FAIL_STAGE_VERIFICATION)
        self.assertFalse(fail_res["verified"])
        self.assertIn("lk2nd_banner", fail_res["missing_signals"])

    def test_parse_mainline_dmesg_verifies_all_four_subsystems_and_catches_errors(self) -> None:
        good_dmesg = """[    0.412345] qcom-spmi-pmic 200f000.spmi: pm8953 regulators registered
[    1.120000] Goodix-TS 3-005d: ID 911, version: 1060
[    1.450000] [drm] Initialized msm 1.12.0 for 1a00000.display-subsystem on minor 0
[    2.310000] wcn36xx a204000.remoteproc:smd-edge:wcnss:wifi: firmware WLAN version 'CNSS-PR-2-0-1-2'
"""
        ok_res = boot_verify.parse_mainline_dmesg("7.3.0-msm8953-mainline", good_dmesg)
        self.assertEqual(ok_res["status"], pkg.STATUS_OK)
        self.assertTrue(ok_res["verified"])
        self.assertTrue(ok_res["kernel_version_matched"])
        self.assertEqual(ok_res["missing_subsystems"], [])
        self.assertEqual(ok_res["errors"], [])

        # Wrong kernel version fails
        bad_ver = boot_verify.parse_mainline_dmesg("3.18.140-lineageos", good_dmesg)
        self.assertEqual(bad_ver["status"], pkg.STATUS_FAIL)
        self.assertFalse(bad_ver["kernel_version_matched"])

        # Missing wcn36xx + probe error on goodix fails
        broken_dmesg = """[    0.412345] pm8953 regulators registered
[    1.120000] goodix-ts: probe of 3-005d failed with error -110
[    1.450000] [drm] Initialized msm 1.12.0
"""
        bad_res = boot_verify.parse_mainline_dmesg("7.3.0", broken_dmesg)
        self.assertEqual(bad_res["status"], pkg.STATUS_FAIL)
        self.assertEqual(bad_res["missing_subsystems"], ["wcn36xx"])
        self.assertFalse(bad_res["subsystems"]["goodix"]["healthy"])
        self.assertTrue(len(bad_res["subsystems"]["goodix"]["probe_errors"]) == 1)

    def test_parse_recovery_audit_verifies_lineageos_watchdog_diag_and_port_8400(self) -> None:
        healthy_out = """LINEAGE_VERSION=18.1-20261201-UNOFFICIAL-X704V
UNAME=3.18.140-lineageos-gf21bb40e154a
DECK_WATCHDOG=1
DEV_DIAG=1
PORT_8400=1
"""
        ok_res = boot_verify.parse_recovery_audit(healthy_out)
        self.assertEqual(ok_res["status"], pkg.STATUS_OK)
        self.assertTrue(ok_res["verified"])
        self.assertEqual(ok_res["missing_checks"], [])

        degraded_out = """LINEAGE_VERSION=18.1-20261201-UNOFFICIAL-X704V
UNAME=3.18.140-lineageos-gf21bb40e154a
DECK_WATCHDOG=1
DEV_DIAG=0
PORT_8400=0
"""
        fail_res = boot_verify.parse_recovery_audit(degraded_out)
        self.assertEqual(fail_res["status"], pkg.STATUS_FAIL)
        self.assertFalse(fail_res["verified"])
        self.assertEqual(sorted(fail_res["missing_checks"]), ["dev_diag", "port_8400"])


class TestLiveCaptureOrchestrator(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="mainline_live_capture_test_")
        self.runtime_root = os.path.join(self.tmpdir, "lab_runtime")
        self.artifacts_dir = Path(self.tmpdir) / "capture_artifacts"

        self.lk2nd_img = Path(self.tmpdir) / "lk2nd-msm8953.img"
        self.lk2nd_bytes = b"ANDROID!lk2nd-msm8953-test-image"
        self.lk2nd_img.write_bytes(self.lk2nd_bytes)
        self.lk2nd_sha = hashlib.sha256(self.lk2nd_bytes).hexdigest()

        self.kernel_img = Path(self.tmpdir) / "linux-7.3.0-tb-x704v.img"
        self.kernel_bytes = b"ANDROID!linux-7.3.0-mainline-test-image"
        self.kernel_img.write_bytes(self.kernel_bytes)
        self.kernel_sha = hashlib.sha256(self.kernel_bytes).hexdigest()

        # Executable stub binaries so _resolve_binary and ram_boot.detect_fastboot_devices resolve
        self.fake_adb = Path(self.tmpdir) / "fake_adb"
        self.fake_fastboot = Path(self.tmpdir) / "fake_fastboot"
        self.fake_ssh = Path(self.tmpdir) / "fake_ssh"
        for stub in (self.fake_adb, self.fake_fastboot, self.fake_ssh):
            stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(stub, 0o755)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_capture_all_defaults_to_standby_without_opt_in_or_execute(self) -> None:
        # 1. Without DECK_LAB_MAINLINE_PROBE=1 -> STANDBY_OPT_IN_REQUIRED, zero side effects
        buf_no_opt = io.StringIO()
        with redirect_stdout(buf_no_opt):
            rc_no_opt = probe.main(
                ["capture-all"],
                env={ENV_RUNTIME_ROOT: self.runtime_root},
            )
        self.assertEqual(rc_no_opt, 0)
        data_no_opt = json.loads(buf_no_opt.getvalue())
        self.assertEqual(data_no_opt["status"], pkg.STATUS_STANDBY)
        self.assertEqual(data_no_opt["reason"], pkg.STANDBY_OPT_IN_REQUIRED)
        self.assertFalse(os.path.exists(self.runtime_root))

        # 2. With DECK_LAB_MAINLINE_PROBE=1 but WITHOUT --execute -> STANDBY_EXECUTE_FLAG_REQUIRED
        invoked: list[list[str]] = []

        def _fail_if_called(argv, **kwargs):
            invoked.append(list(argv))
            raise AssertionError("Subprocess must never be called without --execute")

        res_no_exec = probe.execute_probe(
            "capture-all",
            env={pkg.ENV_OPT_IN: "1", ENV_RUNTIME_ROOT: self.runtime_root},
            artifacts_dir=self.artifacts_dir,
            runner=_fail_if_called,
        )
        self.assertEqual(res_no_exec["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_no_exec["reason"], pkg.STANDBY_EXECUTE_FLAG_REQUIRED)
        self.assertFalse(res_no_exec["capture"]["executed"])
        self.assertEqual(res_no_exec["capture"]["planned_stages"], list(live_capture.STAGE_NAMES))
        self.assertEqual(invoked, [])
        self.assertFalse(self.artifacts_dir.exists())

        # Also verify via CLI main() without --execute
        buf_cli = io.StringIO()
        with redirect_stdout(buf_cli):
            rc_cli = probe.main(
                ["capture-all"],
                env={pkg.ENV_OPT_IN: "1", ENV_RUNTIME_ROOT: self.runtime_root},
            )
        self.assertEqual(rc_cli, 0)
        data_cli = json.loads(buf_cli.getvalue())
        self.assertEqual(data_cli["status"], pkg.STATUS_STANDBY)
        self.assertEqual(data_cli["reason"], pkg.STANDBY_EXECUTE_FLAG_REQUIRED)

    def test_forbidden_fastboot_subcommands_are_blocked_before_runner(self) -> None:
        called: list[list[str]] = []

        def _guard_runner(argv, **kwargs):
            called.append(list(argv))
            raise AssertionError(f"Forbidden command should never reach runner: {argv}")

        for subcmd in ("flash", "erase", "format", "oem", "flashing"):
            res = live_capture.run_checked_fastboot(
                [str(self.fake_fastboot), subcmd, "boot"],
                runner=_guard_runner,
            )
            self.assertEqual(res["status"], pkg.STATUS_FAIL)
            self.assertEqual(res["reason"], pkg.FAIL_FORBIDDEN_COMMAND)
            self.assertFalse(res["executed"])
        self.assertEqual(called, [])

    def _make_happy_runner(self, recorded: list[list[str]], *, fail_stage3_timeout: bool = False):
        ssh_poll_count = {"n": 0}
        adb_recovery_count = {"n": 0}
        in_stage4 = {"active": False}

        def _runner(argv, **kwargs):
            cmd = [str(a) for a in argv]
            recorded.append(cmd)
            exe = os.path.basename(cmd[0])

            # Ensure no forbidden fastboot command is ever emitted
            if exe == "fake_fastboot":
                for tok in cmd[1:]:
                    self.assertNotIn(tok.lower(), ram_boot.FORBIDDEN_FASTBOOT_SUBCOMMANDS)

            if exe == "fake_adb":
                if cmd[1:] == ["devices"]:
                    if in_stage4["active"] and adb_recovery_count["n"] == 0:
                        adb_recovery_count["n"] += 1
                        return subprocess.CompletedProcess(
                            cmd, 0, stdout="List of devices attached\n\n", stderr=""
                        )
                    return subprocess.CompletedProcess(
                        cmd, 0, stdout="List of devices attached\nX704V1234\tdevice\n", stderr=""
                    )
                if "shell" in cmd and "dtc -I fs -O dts" in cmd[-1]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                if "pull" in cmd:
                    dest = Path(cmd[-1])
                    dest.write_text(SAMPLE_DOWNSTREAM_NT51021B_DTS, encoding="utf-8")
                    return subprocess.CompletedProcess(cmd, 0, stdout="1 file pulled.\n", stderr="")
                if "reboot" in cmd and "bootloader" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                if "shell" in cmd and "LINEAGE_VERSION=" in cmd[-1]:
                    out = (
                        "LINEAGE_VERSION=18.1-20261201-UNOFFICIAL-X704V\n"
                        "UNAME=3.18.140-lineageos-gf21bb40e154a\n"
                        "DECK_WATCHDOG=1\n"
                        "DEV_DIAG=1\n"
                        "PORT_8400=1\n"
                    )
                    return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

            if exe == "fake_fastboot":
                if "devices" in cmd:
                    return subprocess.CompletedProcess(
                        cmd, 0, stdout="X704V1234\tfastboot\n", stderr=""
                    )
                if "boot" in cmd:
                    return subprocess.CompletedProcess(
                        cmd, 0, stdout="", stderr="Sending 'boot.img'... OKAY\nBooting... OKAY\n"
                    )
                if "getvar" in cmd:
                    banner = (
                        "(bootloader) version-bootloader: lk2nd-23.1-msm8953\n"
                        "(bootloader) product: lenovo-tb-x704v\n"
                        "(bootloader) lk2nd:device: lenovo-tb-x704v\n"
                    )
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=banner)

            if exe == "fake_ssh":
                remote = cmd[-1]
                if remote == "reboot":
                    in_stage4["active"] = True
                    # SSH returns 255 when remote drops connection on reboot
                    return subprocess.CompletedProcess(
                        cmd, 255, stdout="", stderr="Connection closed by remote host.\n"
                    )
                if "uname -r" in remote:
                    if fail_stage3_timeout:
                        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 1.0))
                    ssh_poll_count["n"] += 1
                    if ssh_poll_count["n"] == 1:
                        return subprocess.CompletedProcess(
                            cmd, 255, stdout="", stderr="ssh: connect to host timed out\n"
                        )
                    payload = (
                        f"7.3.0-msm8953-mainline\n{live_capture.DMESG_BOUNDARY}\n"
                        "[    0.40] pm8953 regulators registered\n"
                        "[    1.10] Goodix-TS 3-005d: ID 911\n"
                        "[    1.50] [drm] Initialized msm 1.12.0\n"
                        "[    2.20] wcn36xx wifi initialized\n"
                    )
                    return subprocess.CompletedProcess(cmd, 0, stdout=payload, stderr="")

            raise AssertionError(f"Unexpected command in mock runner: {cmd}")

        return _runner

    def test_full_four_stage_live_capture_happy_path_and_checkpoints(self) -> None:
        recorded: list[list[str]] = []
        clock = {"t": 0.0}

        def _mono() -> float:
            return clock["t"]

        def _sleep(sec: float) -> None:
            clock["t"] += max(sec, 0.1)

        res = live_capture.run_live_capture(
            execute=True,
            env={pkg.ENV_OPT_IN: "1"},
            artifacts_dir=self.artifacts_dir,
            lk2nd_image=str(self.lk2nd_img),
            lk2nd_sha256=self.lk2nd_sha,
            kernel_image=str(self.kernel_img),
            kernel_sha256=self.kernel_sha,
            adb_bin=str(self.fake_adb),
            fastboot_bin=str(self.fake_fastboot),
            ssh_bin=str(self.fake_ssh),
            stage_timeout_s=10.0,
            command_timeout_s=5.0,
            poll_interval_s=0.5,
            runner=self._make_happy_runner(recorded),
            monotonic_fn=_mono,
            sleep_fn=_sleep,
        )

        self.assertEqual(res["status"], pkg.STATUS_OK, msg=f"Unexpected failure: {res}")
        self.assertTrue(res["executed"])
        self.assertIsNone(res["failed_stage"])
        self.assertEqual(res["completed_stages"], list(live_capture.STAGE_NAMES))

        # Verify every stage wrote its raw log and parsed JSON plus overall checkpoint.json
        for stage_name in live_capture.STAGE_NAMES:
            self.assertTrue((self.artifacts_dir / f"{stage_name}.log").is_file())
            self.assertTrue((self.artifacts_dir / f"{stage_name}.json").is_file())
            self.assertEqual(res["stages"][stage_name]["status"], pkg.STATUS_OK)
        self.assertTrue((self.artifacts_dir / live_capture.CHECKPOINT_FILENAME).is_file())
        self.assertTrue((self.artifacts_dir / live_capture.LOCAL_DTS_FILENAME).is_file())

    def test_stage3_timeout_preserves_stage1_and_stage2_and_resumes_cleanly(self) -> None:
        recorded_run1: list[list[str]] = []
        clock1 = {"t": 0.0}

        def _mono1() -> float:
            return clock1["t"]

        def _sleep1(sec: float) -> None:
            clock1["t"] += max(sec, 1.0)

        res1 = live_capture.run_live_capture(
            execute=True,
            env={pkg.ENV_OPT_IN: "1"},
            artifacts_dir=self.artifacts_dir,
            lk2nd_image=str(self.lk2nd_img),
            lk2nd_sha256=self.lk2nd_sha,
            kernel_image=str(self.kernel_img),
            kernel_sha256=self.kernel_sha,
            adb_bin=str(self.fake_adb),
            fastboot_bin=str(self.fake_fastboot),
            ssh_bin=str(self.fake_ssh),
            stage_timeout_s=2.0,
            command_timeout_s=1.0,
            poll_interval_s=1.0,
            runner=self._make_happy_runner(recorded_run1, fail_stage3_timeout=True),
            monotonic_fn=_mono1,
            sleep_fn=_sleep1,
        )

        self.assertEqual(res1["status"], pkg.STATUS_FAIL)
        self.assertEqual(res1["reason"], pkg.FAIL_STAGE_TIMEOUT)
        self.assertEqual(res1["failed_stage"], live_capture.STAGE_MAINLINE_KERNEL_BOOT)
        self.assertEqual(
            res1["completed_stages"],
            [live_capture.STAGE_DTB_DUMP, live_capture.STAGE_LK2ND_RAM_BOOT],
        )
        # Stage 1 & 2 artifacts must be preserved on disk
        self.assertTrue((self.artifacts_dir / live_capture.LOCAL_DTS_FILENAME).is_file())
        self.assertTrue((self.artifacts_dir / f"{live_capture.STAGE_DTB_DUMP}.json").is_file())
        self.assertTrue((self.artifacts_dir / f"{live_capture.STAGE_LK2ND_RAM_BOOT}.json").is_file())
        self.assertTrue(
            (self.artifacts_dir / f"{live_capture.STAGE_MAINLINE_KERNEL_BOOT}.json").is_file()
        )

        # Resume on the same artifacts_dir: Stages 1 & 2 must be skipped, Stages 3 & 4 complete
        recorded_run2: list[list[str]] = []
        clock2 = {"t": 0.0}

        res2 = live_capture.run_live_capture(
            execute=True,
            resume=True,
            env={pkg.ENV_OPT_IN: "1"},
            artifacts_dir=self.artifacts_dir,
            lk2nd_image=str(self.lk2nd_img),
            lk2nd_sha256=self.lk2nd_sha,
            kernel_image=str(self.kernel_img),
            kernel_sha256=self.kernel_sha,
            adb_bin=str(self.fake_adb),
            fastboot_bin=str(self.fake_fastboot),
            ssh_bin=str(self.fake_ssh),
            stage_timeout_s=10.0,
            command_timeout_s=5.0,
            poll_interval_s=0.5,
            runner=self._make_happy_runner(recorded_run2, fail_stage3_timeout=False),
            monotonic_fn=lambda: clock2["t"],
            sleep_fn=lambda s: clock2.__setitem__("t", clock2["t"] + max(s, 0.1)),
        )

        self.assertEqual(res2["status"], pkg.STATUS_OK, msg=f"Resume failed: {res2}")
        self.assertTrue(res2["resumed"])
        self.assertEqual(
            res2["skipped_stages"],
            [live_capture.STAGE_DTB_DUMP, live_capture.STAGE_LK2ND_RAM_BOOT],
        )
        self.assertEqual(res2["completed_stages"], list(live_capture.STAGE_NAMES))
        # Confirm Stage 1 dtc and Stage 2 lk2nd boot were NOT re-invoked during resume
        joined_run2 = "\n".join(" ".join(c) for c in recorded_run2)
        self.assertNotIn("dtc -I fs -O dts", joined_run2)
        self.assertNotIn(str(self.lk2nd_img), joined_run2)

    def test_missing_adb_or_checksum_mismatch_halts_safely(self) -> None:
        # Missing adb binary -> STANDBY_ADB_MISSING
        res_missing_adb = live_capture.run_live_capture(
            execute=True,
            env={pkg.ENV_OPT_IN: "1"},
            artifacts_dir=self.artifacts_dir / "no_adb",
            adb_bin="/nonexistent/adb",
            which_fn=lambda _name: None,
        )
        self.assertEqual(res_missing_adb["status"], pkg.STATUS_STANDBY)
        self.assertEqual(res_missing_adb["reason"], pkg.STANDBY_ADB_MISSING)
        self.assertEqual(res_missing_adb["failed_stage"], live_capture.STAGE_DTB_DUMP)

        # Bad lk2nd SHA-256 -> FAIL_CHECKSUM_MISMATCH before fastboot boot is ever invoked
        recorded: list[list[str]] = []
        clock = {"t": 0.0}
        res_bad_sha = live_capture.run_live_capture(
            execute=True,
            env={pkg.ENV_OPT_IN: "1"},
            artifacts_dir=self.artifacts_dir / "bad_sha",
            lk2nd_image=str(self.lk2nd_img),
            lk2nd_sha256="0" * 64,
            adb_bin=str(self.fake_adb),
            fastboot_bin=str(self.fake_fastboot),
            ssh_bin=str(self.fake_ssh),
            stage_timeout_s=5.0,
            command_timeout_s=5.0,
            poll_interval_s=0.1,
            runner=self._make_happy_runner(recorded),
            monotonic_fn=lambda: clock["t"],
            sleep_fn=lambda s: clock.__setitem__("t", clock["t"] + max(s, 0.1)),
        )
        self.assertEqual(res_bad_sha["status"], pkg.STATUS_FAIL)
        self.assertEqual(res_bad_sha["reason"], pkg.FAIL_CHECKSUM_MISMATCH)
        self.assertEqual(res_bad_sha["failed_stage"], live_capture.STAGE_LK2ND_RAM_BOOT)
        self.assertFalse(any("boot" in c and str(self.lk2nd_img) in c for c in recorded))


if __name__ == "__main__":
    unittest.main()
