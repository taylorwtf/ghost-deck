#!/usr/bin/env python3
"""Verify deck/ runtime reachability, docs/tools separation, modem_log supervision, and OUI table."""

import ast
import contextlib
import fcntl
import importlib.util
import io
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DECK_DIR = REPO_ROOT / "deck"
BOOT_DIR = REPO_ROOT / "boot"
DOCS_DIR = REPO_ROOT / "docs"
TOOLS_DIR = REPO_ROOT / "tools"
QCSUPER_DIR = DECK_DIR / "lte" / "qcsuper"


def _iter_first_party_deck_files():
    """Yield Path objects under deck/ excluding vendored deck/lte/qcsuper/ and __pycache__."""
    for root, dirs, files in os.walk(DECK_DIR):
        root_path = Path(root)
        # Prune vendored qcsuper and __pycache__
        dirs[:] = [
            d for d in dirs
            if d != "__pycache__" and (root_path / d) != QCSUPER_DIR
        ]
        for fname in sorted(files):
            yield root_path / fname


def _parse_watchdog_files():
    """Extract daemon basenames listed in FILES="..." in deck/deck_watchdog.sh."""
    text = (DECK_DIR / "deck_watchdog.sh").read_text(encoding="utf-8")
    m = re.search(r'^FILES="([^"]+)"', text, flags=re.MULTILINE)
    if not m:
        raise AssertionError("FILES= declaration not found in deck/deck_watchdog.sh")
    return m.group(1).split()


def _parse_supervisor_daemons():
    """Extract DAEMONS list literal from deck/deck_supervisor.py using AST."""
    src = (DECK_DIR / "deck_supervisor.py").read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(DECK_DIR / "deck_supervisor.py"))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "DAEMONS":
                    return ast.literal_eval(node.value)
    raise AssertionError("DAEMONS list not found in deck/deck_supervisor.py")


def _load_rf_collector():
    spec = importlib.util.spec_from_file_location("rf_collector_test", DECK_DIR / "rf_collector.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestDeckLayout(unittest.TestCase):
    def test_no_unreferenced_first_party_scripts_in_deck(self):
        """Every first-party .py/.sh in deck/ must be referenced by boot hooks, supervisors, or deck_server."""
        boot_and_launcher_sources = [
            BOOT_DIR / "99-deck.sh",
            BOOT_DIR / "stage2-service.sh",
            DECK_DIR / "launch_keep.sh",
            DECK_DIR / "deck_server.py",
        ]
        combined_text = "\n".join(
            p.read_text(encoding="utf-8", errors="replace")
            for p in boot_and_launcher_sources
            if p.exists()
        )
        watchdog_files = set(_parse_watchdog_files())
        supervisor_daemons = set(_parse_supervisor_daemons())

        unreferenced = []
        for path in _iter_first_party_deck_files():
            if path.suffix not in (".py", ".sh"):
                continue
            rel = path.relative_to(DECK_DIR).as_posix()
            stem = path.stem
            chroot_path = f"/root/deck/{rel}"

            referenced = (
                (path.suffix == ".py" and stem in watchdog_files)
                or chroot_path in supervisor_daemons
                or rel in combined_text
                or path.name in combined_text
            )
            if not referenced:
                unreferenced.append(rel)

        self.assertEqual(
            unreferenced,
            [],
            f"Unreferenced first-party scripts remain under deck/: {unreferenced}",
        )

    def test_no_markdown_reports_in_deck_and_reports_in_docs(self):
        """Markdown reports must live in docs/, not deck/."""
        deck_md = [
            p.relative_to(DECK_DIR).as_posix()
            for p in _iter_first_party_deck_files()
            if p.suffix.lower() == ".md"
        ]
        self.assertEqual(deck_md, [], f"Markdown files found under deck/: {deck_md}")
        self.assertTrue((DOCS_DIR / "STAGE2_REPORT.md").is_file())
        self.assertTrue((DOCS_DIR / "STAGE2_5_REPORT.md").is_file())

    def test_tools_relocated_and_dead_or_hazardous_scripts_deleted(self):
        """Operator CLIs live in tools/; dead/hazardous scripts are absent."""
        expected_tools = [
            "census.py",
            "db_inspect.py",
            "deck_cycle.py",
            "diag_check.py",
            "lte_dm.py",
            "rfdb.py",
        ]
        for name in expected_tools:
            self.assertTrue((TOOLS_DIR / name).is_file(), f"Missing tools/{name}")
            self.assertFalse((DECK_DIR / name).exists(), f"Duplicate still in deck/{name}")

        deleted_scripts = [
            "atdrv.py",
            "atdrv2.py",
            "direct2.py",
            "ld_test.py",
            "rndis_keep.sh",
            "rs.sh",
            "soak_sample.py",
            "sensor_daemon.py",
            "launch_loggers.sh",
            "lte_restart.py",
        ]
        for name in deleted_scripts:
            self.assertFalse((DECK_DIR / name).exists(), f"Dead/hazardous script still in deck/{name}")
            self.assertFalse((TOOLS_DIR / name).exists(), f"Hazardous script should not be in tools/{name}")

    def test_modem_log_wired_into_supervisors_and_lockfile_guards_duplicates(self):
        """modem_log.py is supervised by both deck_watchdog.sh and deck_supervisor.py, and lockfile exits cleanly."""
        self.assertIn("modem_log", _parse_watchdog_files())
        self.assertIn("/root/deck/modem_log.py", _parse_supervisor_daemons())
        self.assertTrue((DECK_DIR / "modem_log.py").is_file())

        # Verify /tmp/modem_log.lock exclusive-flock single-instance guard
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / "modem_log.lock"
            with open(lock_path, "w") as held_fh:
                fcntl.flock(held_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                code = (
                    f"import sys; sys.path.insert(0, {str(DECK_DIR)!r}); "
                    f"import modem_log; modem_log.LOCK = {str(lock_path)!r}; modem_log.main()"
                )
                proc = subprocess.run(
                    [sys.executable, "-c", code],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("another instance holds", proc.stdout)

    def test_oui_table_non_empty_and_parses_cleanly(self):
        """deck/oui.txt is non-empty, parses cleanly via load_oui(), and resolves known prefixes."""
        oui_path = DECK_DIR / "oui.txt"
        self.assertTrue(oui_path.is_file(), "deck/oui.txt is missing")
        self.assertGreater(oui_path.stat().st_size, 0, "deck/oui.txt must not be 0 bytes")

        rf_collector = _load_rf_collector()
        rf_collector.OUI = str(oui_path)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            oui = rf_collector.load_oui()

        self.assertGreater(len(oui), 1000, "Expected populated IEEE OUI table")
        self.assertNotIn("WARNING", buf.getvalue())

        # Validate format of all loaded entries
        hex6_re = re.compile(r"^[0-9A-F]{6}$")
        for prefix, vendor in oui.items():
            self.assertRegex(prefix, hex6_re)
            self.assertTrue(vendor.strip(), f"Empty vendor for OUI {prefix}")

        # Standard IEEE prefixes resolve to expected vendors
        self.assertIn("Cisco", oui.get("00000C", ""))
        self.assertIn("Raspberry Pi", oui.get("B827EB", ""))
        self.assertIn("Google", oui.get("001A11", ""))
        # Unknown / locally-administered prefix stays empty (ZERO-MOCK)
        self.assertEqual(oui.get("020000", ""), "")

    def test_load_oui_warns_when_missing_or_empty(self):
        """load_oui() logs a startup WARNING when OUI file is missing or yields 0 entries."""
        rf_collector = _load_rf_collector()
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "does_not_exist.txt"
            rf_collector.OUI = str(missing)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                res = rf_collector.load_oui()
            self.assertEqual(res, {})
            self.assertIn("WARNING", buf.getvalue())

            empty = Path(td) / "empty_oui.txt"
            empty.write_text("# comment only\n", encoding="utf-8")
            rf_collector.OUI = str(empty)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                res = rf_collector.load_oui()
            self.assertEqual(res, {})
            self.assertIn("WARNING", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
