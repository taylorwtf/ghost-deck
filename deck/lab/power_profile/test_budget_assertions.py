#!/usr/bin/env python3
"""Unit tests for shared power_profile budget evaluator and inline CLI verdicts.

Strictly Python 3 standard library only, offline-first, and self-contained inside
``deck/lab/power_profile/``.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab.power_profile import (
    ENV_OPT_IN,
    EXIT_CODE_FAIL,
    EXIT_CODE_INSUFFICIENT_DATA,
    EXIT_CODE_INVALID_ARGS,
    EXIT_CODE_PASS,
    STATUS_OK,
    VERDICT_FAIL,
    VERDICT_INSUFFICIENT_DATA,
    VERDICT_PASS,
)
from deck.lab.power_profile import budgets
from deck.lab.power_profile import probe
from deck.lab.power_profile import profiles


def _write_node(path: Path, value: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{value}\n", encoding="utf-8")
    os.chmod(path, mode)


def _build_synthetic_sysfs(
    root: Path,
    *,
    current_now: Optional[str] = "500000",
    voltage_now: Optional[str] = "3900000",
    tsens_temp: Optional[str] = "420",
    cpu_governor: str = "interactive",
    cpu_max_freq: str = "2016000",
    gpu_governor: str = "msm-adreno-tz",
) -> Path:
    """Create a minimal synthetic sysfs tree for offline unit testing."""
    (root / "devices").mkdir(parents=True, exist_ok=True)
    (root / "class").mkdir(parents=True, exist_ok=True)
    (root / "block").mkdir(parents=True, exist_ok=True)

    # cpufreq cpu0
    cpu0 = root / "devices" / "system" / "cpu" / "cpu0" / "cpufreq"
    _write_node(cpu0 / "scaling_governor", cpu_governor, 0o644)
    _write_node(
        cpu0 / "scaling_available_governors",
        "interactive powersave conservative ondemand performance",
        0o444,
    )
    _write_node(cpu0 / "scaling_min_freq", "652800", 0o644)
    _write_node(cpu0 / "scaling_max_freq", cpu_max_freq, 0o644)
    _write_node(cpu0 / "scaling_cur_freq", "1401600", 0o444)
    _write_node(
        cpu0 / "scaling_available_frequencies",
        "652800 1036800 1401600 1689600 2016000",
        0o444,
    )
    _write_node(cpu0 / "cpuinfo_min_freq", "652800", 0o444)
    _write_node(cpu0 / "cpuinfo_max_freq", "2016000", 0o444)

    # devfreq gpu
    gpu = root / "class" / "devfreq" / "1c00000.qcom,kgsl-3d0"
    _write_node(gpu / "governor", gpu_governor, 0o644)
    _write_node(
        gpu / "available_governors",
        "msm-adreno-tz powersave performance simple_ondemand",
        0o444,
    )
    _write_node(gpu / "min_freq", "133330000", 0o644)
    _write_node(gpu / "max_freq", "650000000", 0o644)
    _write_node(gpu / "cur_freq", "320000000", 0o444)
    _write_node(
        gpu / "available_frequencies",
        "133330000 216000000 320000000 510000000 650000000",
        0o444,
    )

    # battery telemetry
    bat = root / "class" / "power_supply" / "battery"
    _write_node(bat / "capacity", "65", 0o444)
    _write_node(bat / "status", "Discharging", 0o444)
    _write_node(bat / "temp", "320", 0o444)
    if current_now is not None:
        _write_node(bat / "current_now", current_now, 0o444)
    if voltage_now is not None:
        _write_node(bat / "voltage_now", voltage_now, 0o444)

    # thermal zone
    if tsens_temp is not None:
        tz0 = root / "class" / "thermal" / "thermal_zone0"
        _write_node(tz0 / "type", "tsens_tz_sensor0", 0o444)
        _write_node(tz0 / "temp", tsens_temp, 0o444)

    return root


def _write_json(path: Path, payload: Any) -> Path:
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _write_jsonl_lines(path: Path, lines: List[str]) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class TestBudgetSchemaValidation(unittest.TestCase):
    def test_verdict_constants_and_exit_code_mapping(self) -> None:
        self.assertEqual(VERDICT_PASS, "PASS")
        self.assertEqual(VERDICT_FAIL, "FAIL")
        self.assertEqual(VERDICT_INSUFFICIENT_DATA, "INSUFFICIENT_DATA")
        self.assertEqual(budgets.verdict_to_exit_code(VERDICT_PASS), EXIT_CODE_PASS)
        self.assertEqual(budgets.verdict_to_exit_code(VERDICT_FAIL), EXIT_CODE_FAIL)
        self.assertEqual(
            budgets.verdict_to_exit_code(VERDICT_INSUFFICIENT_DATA),
            EXIT_CODE_INSUFFICIENT_DATA,
        )
        with self.assertRaises(ValueError):
            budgets.verdict_to_exit_code("UNKNOWN")

    def test_valid_budget_normalization(self) -> None:
        raw = {
            "schema_version": 1,
            "name": "soak_60m",
            "description": "60-minute graduation budget",
            "limits": {
                "max_mean_mw": 2000,
                "max_peak_mw": 2500.5,
                "max_mean_temp_c": 45.0,
                "max_peak_temp_c": 52.0,
                "min_voltage_now": 3500000,
                "min_samples": 10,
                "min_valid_mw_samples": 10,
                "min_valid_temp_samples": 10,
                "min_valid_voltage_samples": 10,
                "max_mean_delta_mw": -100.0,
                "max_mean_delta_max_temp_c": -1.0,
            },
        }
        validated = budgets.validate_budget(raw)
        self.assertEqual(validated["schema_version"], 1)
        self.assertEqual(validated["name"], "soak_60m")
        self.assertEqual(validated["limits"]["max_mean_mw"], 2000.0)
        self.assertEqual(validated["limits"]["min_samples"], 10)

    def test_invalid_budgets_rejected(self) -> None:
        bad_cases = [
            "not-a-dict",
            {},
            {"schema_version": 2, "limits": {"max_mean_mw": 2000}},
            {"schema_version": True, "limits": {"max_mean_mw": 2000}},
            {"schema_version": "1", "limits": {"max_mean_mw": 2000}},
            {"schema_version": 1, "limits": {}},
            {"schema_version": 1, "limits": "bad"},
            {"schema_version": 1, "extra_key": 1, "limits": {"max_mean_mw": 2000}},
            {"schema_version": 1, "limits": {"unknown_rule": 100}},
            {"schema_version": 1, "limits": {"max_mean_mw": float("nan")}},
            {"schema_version": 1, "limits": {"max_mean_mw": float("inf")}},
            {"schema_version": 1, "limits": {"max_mean_mw": True}},
            {"schema_version": 1, "limits": {"min_samples": 0}},
            {"schema_version": 1, "limits": {"min_samples": -1}},
            {"schema_version": 1, "limits": {"min_samples": 2.5}},
            {"schema_version": 1, "limits": {"min_valid_mw_samples": True}},
            {"schema_version": 1, "name": 123, "limits": {"max_mean_mw": 2000}},
        ]
        for case in bad_cases:
            with self.subTest(case=case):
                with self.assertRaises(budgets.BudgetValidationError):
                    budgets.validate_budget(case)

    def test_load_budget_missing_and_malformed_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.json"
            with self.assertRaises(budgets.BudgetValidationError):
                budgets.load_budget(missing)

            corrupt = Path(tmp) / "corrupt.json"
            corrupt.write_text("{bad json", encoding="utf-8")
            with self.assertRaises(budgets.BudgetValidationError):
                budgets.load_budget(corrupt)

            nan_file = Path(tmp) / "nan.json"
            nan_file.write_text(
                '{"schema_version": 1, "limits": {"max_mean_mw": NaN}}',
                encoding="utf-8",
            )
            with self.assertRaises(budgets.BudgetValidationError):
                budgets.load_budget(nan_file)


class TestBudgetRuleEvaluation(unittest.TestCase):
    def test_pass_verdict_all_rules(self) -> None:
        samples = [
            {
                "event": "profile_sample",
                "mW": 1500,
                "max_temp_c": 40.0,
                "voltage_now": 3850000,
                "delta_mW": -250.0,
                "delta_max_temp_c": -2.0,
            },
            {
                "event": "profile_sample",
                "mW": 1700,
                "max_temp_c": 42.0,
                "voltage_now": 3800000,
                "delta_mW": -150.0,
                "delta_max_temp_c": -1.0,
            },
        ]
        budget = {
            "schema_version": 1,
            "name": "all_pass",
            "limits": {
                "min_samples": 2,
                "min_valid_mw_samples": 2,
                "min_valid_temp_samples": 2,
                "min_valid_voltage_samples": 2,
                "max_mean_mw": 1600.0,
                "max_peak_mw": 1700.0,
                "max_mean_temp_c": 41.0,
                "max_peak_temp_c": 42.0,
                "min_voltage_now": 3800000,
                "max_mean_delta_mw": -200.0,
                "max_mean_delta_max_temp_c": -1.5,
            },
        }
        verdict = budgets.evaluate_samples(samples, budget)
        self.assertEqual(verdict["verdict"], VERDICT_PASS)
        self.assertEqual(verdict["exit_code"], EXIT_CODE_PASS)
        self.assertEqual(verdict["failed_rules"], 0)
        self.assertEqual(verdict["insufficient_data_rules"], 0)
        self.assertEqual(verdict["passed_rules"], len(budget["limits"]))
        self.assertEqual(verdict["budget_name"], "all_pass")

    def test_threshold_breaches_return_fail(self) -> None:
        base_samples = [
            {
                "event": "profile_sample",
                "mW": 2100,
                "max_temp_c": 48.0,
                "voltage_now": 3400000,
                "delta_mW": 50.0,
                "delta_max_temp_c": 1.5,
            }
        ]
        breach_cases = [
            ("max_mean_mw", 2000.0),
            ("max_peak_mw", 2000.0),
            ("max_mean_temp_c", 45.0),
            ("max_peak_temp_c", 45.0),
            ("min_voltage_now", 3500000),
            ("max_mean_delta_mw", -50.0),
            ("max_mean_delta_max_temp_c", -0.5),
        ]
        for key, threshold in breach_cases:
            with self.subTest(rule=key):
                verdict = budgets.evaluate_samples(
                    base_samples,
                    {"schema_version": 1, "limits": {key: threshold}},
                )
                self.assertEqual(verdict["verdict"], VERDICT_FAIL)
                self.assertEqual(verdict["exit_code"], EXIT_CODE_FAIL)
                self.assertEqual(verdict["failed_rules"], 1)
                self.assertEqual(verdict["rules"][0]["verdict"], VERDICT_FAIL)

    def test_missing_telemetry_and_sample_counts_return_insufficient_data(self) -> None:
        samples = [
            {
                "event": "baseline_sample",
                "mW": None,
                "max_temp_c": None,
                "battery": {"voltage_now": None},
            }
        ]
        for key, threshold in [
            ("max_mean_mw", 2000.0),
            ("max_peak_mw", 2000.0),
            ("max_mean_temp_c", 45.0),
            ("max_peak_temp_c", 45.0),
            ("min_voltage_now", 3500000),
            ("max_mean_delta_mw", -50.0),
            ("max_mean_delta_max_temp_c", -0.5),
            ("min_samples", 5),
            ("min_valid_mw_samples", 1),
            ("min_valid_temp_samples", 1),
            ("min_valid_voltage_samples", 1),
        ]:
            with self.subTest(rule=key):
                verdict = budgets.evaluate_samples(
                    samples,
                    {"schema_version": 1, "limits": {key: threshold}},
                )
                self.assertEqual(verdict["verdict"], VERDICT_INSUFFICIENT_DATA)
                self.assertEqual(verdict["exit_code"], EXIT_CODE_INSUFFICIENT_DATA)
                self.assertEqual(verdict["insufficient_data_rules"], 1)

    def test_fail_takes_precedence_over_insufficient_data(self) -> None:
        samples = [{"event": "baseline_sample", "mW": 3000, "max_temp_c": None}]
        verdict = budgets.evaluate_samples(
            samples,
            {
                "schema_version": 1,
                "limits": {
                    "max_mean_mw": 2000.0,
                    "max_mean_temp_c": 45.0,
                },
            },
        )
        self.assertEqual(verdict["verdict"], VERDICT_FAIL)
        self.assertEqual(verdict["exit_code"], EXIT_CODE_FAIL)
        self.assertEqual(verdict["failed_rules"], 1)
        self.assertEqual(verdict["insufficient_data_rules"], 1)


class TestStage1InlineBudgetGating(unittest.TestCase):
    def test_run_benchmark_without_budget_preserves_legacy_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys", current_now=None)
            log_path = os.path.join(tmp, "bench.jsonl")
            res = probe.run_benchmark(
                duration_seconds=0.1,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                max_samples=2,
            )
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["valid_mw_samples"], 0)
            self.assertNotIn("budget_verdict", res)

    def test_run_benchmark_with_budget_pass_fail_and_insufficient_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys",
                current_now="500000",
                voltage_now="3900000",
                tsens_temp="420",
            )
            # mW = int(500000 * 3900000 / 1e9) = 1950, temp = 42.0
            pass_budget = {
                "schema_version": 1,
                "limits": {
                    "min_valid_mw_samples": 2,
                    "max_mean_mw": 2000.0,
                    "max_peak_temp_c": 45.0,
                    "min_voltage_now": 3800000,
                },
            }
            res_pass = probe.run_benchmark(
                duration_seconds=0.1,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                log_path=os.path.join(tmp, "pass.jsonl"),
                env={ENV_OPT_IN: "1"},
                max_samples=2,
                budget=pass_budget,
            )
            self.assertEqual(res_pass["status"], STATUS_OK)
            self.assertEqual(res_pass["budget_verdict"]["verdict"], VERDICT_PASS)
            self.assertEqual(res_pass["budget_verdict"]["exit_code"], EXIT_CODE_PASS)

            fail_budget = {
                "schema_version": 1,
                "limits": {"max_mean_mw": 1500.0},
            }
            res_fail = probe.run_benchmark(
                duration_seconds=0.1,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                log_path=os.path.join(tmp, "fail.jsonl"),
                env={ENV_OPT_IN: "1"},
                max_samples=2,
                budget=fail_budget,
            )
            self.assertEqual(res_fail["budget_verdict"]["verdict"], VERDICT_FAIL)
            self.assertEqual(res_fail["budget_verdict"]["exit_code"], EXIT_CODE_FAIL)

            # Remove current_now -> INSUFFICIENT_DATA
            os.unlink(sys_root / "class" / "power_supply" / "battery" / "current_now")
            res_insuff = probe.run_benchmark(
                duration_seconds=0.1,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                log_path=os.path.join(tmp, "insuff.jsonl"),
                env={ENV_OPT_IN: "1"},
                max_samples=2,
                budget=pass_budget,
            )
            self.assertEqual(
                res_insuff["budget_verdict"]["verdict"], VERDICT_INSUFFICIENT_DATA
            )
            self.assertEqual(
                res_insuff["budget_verdict"]["exit_code"], EXIT_CODE_INSUFFICIENT_DATA
            )


class TestStage2VoltageLoggingAndBudgetGating(unittest.TestCase):
    def test_profile_sample_logs_real_voltage_now_and_none_when_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys",
                current_now="400000",
                voltage_now="3920000",
                tsens_temp="410",
            )
            log_path = Path(tmp) / "profile_with_v.jsonl"
            session = profiles.PowerProfileSession(
                profile="recon_low_heat",
                deadman_seconds=5.0,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "lock1"),
                snapshot_path=os.path.join(tmp, "snap1.json"),
                log_path=str(log_path),
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res = session.run(duration_seconds=0.1)
            self.assertEqual(res["status"], STATUS_OK)
            self.assertNotIn("budget_verdict", res)

            records = [
                json.loads(line)
                for line in log_path.read_text(encoding="utf-8").splitlines()
            ]
            sample_recs = [r for r in records if r.get("event") == "profile_sample"]
            self.assertGreaterEqual(len(sample_recs), 1)
            for rec in sample_recs:
                self.assertEqual(rec["voltage_now"], 3920000)

            # Remove voltage_now -> logged as None (ZERO-MOCK)
            os.unlink(sys_root / "class" / "power_supply" / "battery" / "voltage_now")
            log_missing = Path(tmp) / "profile_no_v.jsonl"
            session2 = profiles.PowerProfileSession(
                profile="recon_low_heat",
                deadman_seconds=5.0,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "lock2"),
                snapshot_path=os.path.join(tmp, "snap2.json"),
                log_path=str(log_missing),
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res2 = session2.run(duration_seconds=0.1)
            self.assertEqual(res2["status"], STATUS_OK)
            records2 = [
                json.loads(line)
                for line in log_missing.read_text(encoding="utf-8").splitlines()
            ]
            sample_recs2 = [r for r in records2 if r.get("event") == "profile_sample"]
            self.assertGreaterEqual(len(sample_recs2), 1)
            for rec in sample_recs2:
                self.assertIn("voltage_now", rec)
                self.assertIsNone(rec["voltage_now"])

    def test_stage2_budget_fail_still_restores_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys",
                current_now="600000",
                voltage_now="3900000",
                tsens_temp="460",
            )
            snap_path = os.path.join(tmp, "snap.json")
            session = profiles.PowerProfileSession(
                profile="recon_low_heat",
                deadman_seconds=5.0,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "lock"),
                snapshot_path=snap_path,
                log_path=os.path.join(tmp, "profile.jsonl"),
                env={ENV_OPT_IN: "1"},
                install_signals=False,
                budget={
                    "schema_version": 1,
                    "limits": {
                        "max_mean_mw": 1000.0,
                        "min_voltage_now": 3500000,
                    },
                },
            )
            res = session.run(duration_seconds=0.1)
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["budget_verdict"]["verdict"], VERDICT_FAIL)
            self.assertEqual(res["budget_verdict"]["exit_code"], EXIT_CODE_FAIL)
            # Baseline governor MUST be restored even when budget fails
            cpu0_gov = (
                sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_governor"
            ).read_text(encoding="utf-8").strip()
            self.assertEqual(cpu0_gov, "interactive")
            self.assertFalse(os.path.exists(snap_path))


class TestOfflineJsonlAndCliExitCodes(unittest.TestCase):
    def test_offline_stage1_stage2_and_cross_log_delta_evaluation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            stage1_log = _write_jsonl_lines(
                tmp_path / "baseline_benchmark.jsonl",
                [
                    json.dumps(
                        {
                            "event": "baseline_sample",
                            "mW": 2000,
                            "max_temp_c": 45.0,
                            "battery": {"voltage_now": "3900000"},
                        }
                    ),
                    "NOT VALID JSON LINE",
                    json.dumps(
                        {
                            "event": "baseline_sample",
                            "mW": 2200,
                            "max_temp_c": 47.0,
                            "battery": {"voltage_now": "3880000"},
                        }
                    ),
                ],
            )
            # Stage 2 log without inline delta_mW -> computed cross-log against Stage 1
            stage2_log = _write_jsonl_lines(
                tmp_path / "profile_session.jsonl",
                [
                    json.dumps({"event": "profile_applied", "profile": "recon_low_heat"}),
                    json.dumps(
                        {
                            "event": "profile_sample",
                            "mW": 1700,
                            "max_temp_c": 42.0,
                            "voltage_now": 3860000,
                            "delta_mW": None,
                            "delta_max_temp_c": None,
                        }
                    ),
                    json.dumps(
                        {
                            "event": "profile_sample",
                            "mW": 1900,
                            "max_temp_c": 44.0,
                            "voltage_now": 3850000,
                            "delta_mW": None,
                            "delta_max_temp_c": None,
                        }
                    ),
                ],
            )
            budget = {
                "schema_version": 1,
                "name": "soak_graduation",
                "limits": {
                    "min_samples": 2,
                    "max_mean_mw": 1850.0,
                    "max_peak_temp_c": 45.0,
                    "min_voltage_now": 3800000,
                    "max_mean_delta_mw": -250.0,
                    "max_mean_delta_max_temp_c": -2.5,
                },
            }
            res = budgets.evaluate_jsonl_logs(
                budget, stage1_log=stage1_log, stage2_log=stage2_log
            )
            self.assertEqual(res["verdict"], VERDICT_PASS)
            self.assertEqual(res["exit_code"], EXIT_CODE_PASS)
            self.assertEqual(res["sources"][0]["malformed_lines"], 1)
            # Stage 1 mean_mw=2100, Stage 2 mean_mw=1800 => delta -300.0
            self.assertEqual(res["budget_verdict"]["metrics"]["mean_delta_mW"], -300.0)
            # Stage 1 mean_temp=46.0, Stage 2 mean_temp=43.0 => delta -3.0
            self.assertEqual(
                res["budget_verdict"]["metrics"]["mean_delta_max_temp_c"], -3.0
            )
            self.assertIn("stage1_baseline_metrics", res)

    def test_budgets_cli_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            log_ok = _write_jsonl_lines(
                tmp_path / "ok.jsonl",
                [
                    json.dumps(
                        {
                            "event": "baseline_sample",
                            "mW": 1500,
                            "max_temp_c": 40.0,
                            "battery": {"voltage_now": "3900000"},
                        }
                    )
                ],
            )
            log_missing_mw = _write_jsonl_lines(
                tmp_path / "missing_mw.jsonl",
                [
                    json.dumps(
                        {
                            "event": "baseline_sample",
                            "mW": None,
                            "max_temp_c": 40.0,
                            "battery": {"voltage_now": "3900000"},
                        }
                    )
                ],
            )
            b_pass = _write_json(
                tmp_path / "pass.json",
                {"schema_version": 1, "limits": {"max_mean_mw": 1800.0}},
            )
            b_fail = _write_json(
                tmp_path / "fail.json",
                {"schema_version": 1, "limits": {"max_mean_mw": 1200.0}},
            )
            b_bad = _write_json(tmp_path / "bad.json", {"schema_version": 99, "limits": {}})

            def _run_cli(argv: List[str]) -> tuple[int, Dict[str, Any]]:
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = budgets.main(argv)
                return rc, json.loads(buf.getvalue())

            rc, out = _run_cli(["--budget", str(b_pass), "--log", str(log_ok)])
            self.assertEqual(rc, EXIT_CODE_PASS)
            self.assertEqual(out["verdict"], VERDICT_PASS)

            rc, out = _run_cli(["--budget", str(b_fail), "--stage1-log", str(log_ok)])
            self.assertEqual(rc, EXIT_CODE_FAIL)
            self.assertEqual(out["verdict"], VERDICT_FAIL)

            rc, out = _run_cli(
                ["--budget", str(b_pass), "--stage1-log", str(log_missing_mw)]
            )
            self.assertEqual(rc, EXIT_CODE_INSUFFICIENT_DATA)
            self.assertEqual(out["verdict"], VERDICT_INSUFFICIENT_DATA)

            # Invalid budget -> exit 2
            rc, _ = _run_cli(["--budget", str(b_bad), "--stage1-log", str(log_ok)])
            self.assertEqual(rc, EXIT_CODE_INVALID_ARGS)

            # Missing log argument -> exit 2
            rc, _ = _run_cli(["--budget", str(b_pass)])
            self.assertEqual(rc, EXIT_CODE_INVALID_ARGS)

            # Nonexistent log file -> exit 2
            rc, _ = _run_cli(
                ["--budget", str(b_pass), "--stage1-log", str(tmp_path / "nope.jsonl")]
            )
            self.assertEqual(rc, EXIT_CODE_INVALID_ARGS)

    def test_probe_and_profiles_cli_budget_exit_codes_and_direct_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sys_root = _build_synthetic_sysfs(
                tmp_path / "sys",
                current_now="500000",
                voltage_now="3900000",
                tsens_temp="420",
            )
            b_pass = _write_json(
                tmp_path / "pass.json",
                {
                    "schema_version": 1,
                    "limits": {
                        "max_mean_mw": 2100.0,
                        "max_peak_temp_c": 45.0,
                        "min_voltage_now": 3800000,
                    },
                },
            )
            b_fail = _write_json(
                tmp_path / "fail.json",
                {"schema_version": 1, "limits": {"max_mean_mw": 1000.0}},
            )
            b_insuff = _write_json(
                tmp_path / "insuff.json",
                {"schema_version": 1, "limits": {"min_samples": 100}},
            )

            env = dict(os.environ)
            env.pop("PYTHONPATH", None)
            env[ENV_OPT_IN] = "1"

            probe_script = REPO_ROOT / "deck" / "lab" / "power_profile" / "probe.py"
            profiles_script = REPO_ROOT / "deck" / "lab" / "power_profile" / "profiles.py"
            budgets_script = REPO_ROOT / "deck" / "lab" / "power_profile" / "budgets.py"

            # Direct chroot-style --help works without PYTHONPATH
            for script in (probe_script, profiles_script, budgets_script):
                proc = subprocess.run(
                    [sys.executable, str(script), "--help"],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    env=env,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)

            # probe.py: PASS (0), FAIL (1), INSUFFICIENT_DATA (3), INVALID (2)
            for budget_file, expected_rc, expected_verdict in [
                (b_pass, EXIT_CODE_PASS, VERDICT_PASS),
                (b_fail, EXIT_CODE_FAIL, VERDICT_FAIL),
                (b_insuff, EXIT_CODE_INSUFFICIENT_DATA, VERDICT_INSUFFICIENT_DATA),
            ]:
                proc = subprocess.run(
                    [
                        sys.executable,
                        str(probe_script),
                        "--sys-root",
                        str(sys_root),
                        "--benchmark-seconds",
                        "0.05",
                        "--interval",
                        "0.05",
                        "--max-samples",
                        "2",
                        "--log-path",
                        str(tmp_path / f"probe_{expected_rc}.jsonl"),
                        "--budget",
                        str(budget_file),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    env=env,
                    check=False,
                )
                self.assertEqual(proc.returncode, expected_rc, proc.stderr)
                payload = json.loads(proc.stdout)
                self.assertEqual(payload["budget_verdict"]["verdict"], expected_verdict)

            # probe.py: --budget without --benchmark-seconds > 0 -> exit 2
            proc_bad = subprocess.run(
                [
                    sys.executable,
                    str(probe_script),
                    "--sys-root",
                    str(sys_root),
                    "--budget",
                    str(b_pass),
                ],
                capture_output=True,
                text=True,
                timeout=15,
                env=env,
                check=False,
            )
            self.assertEqual(proc_bad.returncode, EXIT_CODE_INVALID_ARGS)

            # profiles.py: PASS (0), FAIL (1), INSUFFICIENT_DATA (3), --restore + --budget (2)
            for budget_file, expected_rc, expected_verdict in [
                (b_pass, EXIT_CODE_PASS, VERDICT_PASS),
                (b_fail, EXIT_CODE_FAIL, VERDICT_FAIL),
                (b_insuff, EXIT_CODE_INSUFFICIENT_DATA, VERDICT_INSUFFICIENT_DATA),
            ]:
                proc = subprocess.run(
                    [
                        sys.executable,
                        str(profiles_script),
                        "--profile",
                        "recon_low_heat",
                        "--deadman-seconds",
                        "5",
                        "--duration-seconds",
                        "0.08",
                        "--interval",
                        "0.05",
                        "--sys-root",
                        str(sys_root),
                        "--out-dir",
                        str(tmp_path / f"out_{expected_rc}"),
                        "--budget",
                        str(budget_file),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    env=env,
                    check=False,
                )
                self.assertEqual(proc.returncode, expected_rc, proc.stderr)
                payload = json.loads(proc.stdout)
                self.assertEqual(payload["budget_verdict"]["verdict"], expected_verdict)

            proc_restore_bad = subprocess.run(
                [
                    sys.executable,
                    str(profiles_script),
                    "--restore",
                    "--sys-root",
                    str(sys_root),
                    "--budget",
                    str(b_pass),
                ],
                capture_output=True,
                text=True,
                timeout=15,
                env=env,
                check=False,
            )
            self.assertEqual(proc_restore_bad.returncode, EXIT_CODE_INVALID_ARGS)


if __name__ == "__main__":
    unittest.main()
