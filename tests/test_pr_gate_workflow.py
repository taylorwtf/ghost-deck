#!/usr/bin/env python3
"""Regression tests for .github/workflows/pr-gate.yml test coverage and diagnostics."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PR_GATE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "pr-gate.yml"
TIER1_SCRIPT_TEST = REPO_ROOT / "tests" / "test_kernel_tier1_scripts.sh"


def _extract_step_block(workflow_text: str, step_name_prefix: str) -> str:
    """Return the indented block for a step whose name starts with ``step_name_prefix``."""
    lines = workflow_text.splitlines()
    start_idx = None
    for idx, line in enumerate(lines):
        if re.match(r"^\s*-\s+name:\s+" + re.escape(step_name_prefix), line):
            start_idx = idx
            break
    if start_idx is None:
        raise AssertionError(f"Step starting with {step_name_prefix!r} not found in {PR_GATE_WORKFLOW}")

    step_indent = len(lines[start_idx]) - len(lines[start_idx].lstrip(" "))
    end_idx = len(lines)
    for idx in range(start_idx + 1, len(lines)):
        line = lines[idx]
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent <= step_indent and line.lstrip(" ").startswith("- "):
            end_idx = idx
            break
    return "\n".join(lines[start_idx:end_idx])


class TestPrGateWorkflow(unittest.TestCase):
    def setUp(self) -> None:
        self.workflow_text = PR_GATE_WORKFLOW.read_text(encoding="utf-8")

    def test_tier1_script_test_file_exists(self) -> None:
        self.assertTrue(
            TIER1_SCRIPT_TEST.is_file(),
            f"Expected {TIER1_SCRIPT_TEST} to exist",
        )

    def test_gate_step_runs_kernel_tier1_scripts(self) -> None:
        gate_step = _extract_step_block(self.workflow_text, "Gate suite")
        self.assertIn("kernel tier1", gate_step.splitlines()[0].lower())
        self.assertIn("python3 -W default -m unittest discover -s tests", gate_step)
        self.assertIn("sh tests/test_watchdog_trust.sh", gate_step)
        self.assertRegex(
            gate_step,
            r"timeout\s+\d+\s+sh\s+tests/test_kernel_tier1_scripts\.sh\s*>/tmp/gate_tier1\.out\s+2>&1",
        )
        self.assertIn("GATE RED: kernel tier1 scripts failed.", gate_step)

    def test_diagnostics_step_prints_kernel_tier1_output(self) -> None:
        diag_step = _extract_step_block(self.workflow_text, "Diagnostics")
        self.assertIn("if: always()", diag_step)
        self.assertIn("set +e", diag_step)
        self.assertIn("=== kernel tier1 ===", diag_step)
        self.assertRegex(
            diag_step,
            r"grep\s+-E\s+'?\^FAIL:\s+'?\s+/tmp/gate_tier1\.out\s+2>/dev/null",
        )
        self.assertRegex(
            diag_step,
            r"tail\s+-\d+\s+/tmp/gate_tier1\.out\s+2>/dev/null",
        )


if __name__ == "__main__":
    unittest.main()
