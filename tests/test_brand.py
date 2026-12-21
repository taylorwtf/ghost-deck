#!/usr/bin/env python3
"""Unit tests for shared CLI brand helpers (deck/brand.py and deck/brand.sh).

Verifies:
1. Canonical 6-line UTF-8 GHOST DECK wordmark matches README.md:L4-L9,
   has zero trailing whitespace, no ANSI escapes, and max width <= 79 cols.
2. Wide interactive TTY (>= 80 cols) renders wordmark + [ghost-deck:<tool>].
3. Narrow interactive TTY (< 80 cols) falls back to compact single-line header.
4. Non-TTY streams, --json, --quiet, --no-banner, and GHOST_DECK_NO_BANNER=1
   emit zero decorative banner lines.
5. POSIX shell helper (deck/brand.sh) passes `sh -n` and matches deck/brand.py
   across wide TTY, narrow TTY, non-TTY pipe, GHOST_DECK_NO_BANNER=1, and tags.
6. Migrated CLIs emit unified [ghost-deck:<tool>] tags and respect --json,
   --quiet, --no-banner, and non-TTY suppression.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import pty
import re
import select
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck import brand  # noqa: E402


class _FakeTTY(io.StringIO):
    def __init__(self, tty: bool = True) -> None:
        super().__init__()
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


def _run_in_pty(cmd: list[str], env: dict[str, str], timeout: float = 5.0) -> str:
    """Run a command attached to a real PTY so [ -t 1 ] and isatty() are True."""
    master_fd, slave_fd = pty.openpty()
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            env=env,
            close_fds=True,
        )
        os.close(slave_fd)
        slave_fd = -1
        chunks: list[bytes] = []
        while True:
            r, _, _ = select.select([master_fd], [], [], 0.2)
            if r:
                try:
                    data = os.read(master_fd, 4096)
                except OSError:
                    break
                if not data:
                    break
                chunks.append(data)
            elif proc.poll() is not None:
                # Drain any remaining bytes
                while True:
                    r2, _, _ = select.select([master_fd], [], [], 0.05)
                    if not r2:
                        break
                    try:
                        data = os.read(master_fd, 4096)
                    except OSError:
                        break
                    if not data:
                        break
                    chunks.append(data)
                break
        proc.wait(timeout=timeout)
        return b"".join(chunks).decode("utf-8", errors="replace").replace("\r\n", "\n")
    finally:
        if slave_fd >= 0:
            os.close(slave_fd)
        os.close(master_fd)


class TestBrandWordmarkAndFormatting(unittest.TestCase):
    def test_wordmark_matches_readme_and_width_limits(self) -> None:
        readme_lines = (REPO_ROOT / "README.md").read_text(encoding="utf-8").splitlines()
        canonical = tuple(line.rstrip() for line in readme_lines[3:9])
        self.assertEqual(len(brand.WORDMARK_LINES), 6)
        self.assertEqual(brand.WORDMARK_LINES, canonical)

        for idx, line in enumerate(brand.WORDMARK_LINES, 1):
            self.assertEqual(line, line.rstrip(), f"Line {idx} has trailing whitespace")
            self.assertLessEqual(len(line), 79, f"Line {idx} exceeds 79 columns: {len(line)}")
            self.assertNotIn("\x1b", line, f"Line {idx} contains ANSI escape codes")

        self.assertEqual(max(len(line) for line in brand.WORDMARK_LINES), 79)

    def test_tag_and_status_normalization(self) -> None:
        self.assertEqual(brand.format_tag("deck_server"), "[ghost-deck:deck-server]")
        self.assertEqual(brand.format_tag("RTL-LAB GATES"), "[ghost-deck:rtl-lab-gates]")
        self.assertEqual(brand.format_tag("  "), "[ghost-deck:cli]")
        self.assertEqual(
            brand.format_status("sensor-probe", "ready"),
            "[ghost-deck:sensor-probe] ready",
        )
        self.assertEqual(brand.format_status("stage2"), "[ghost-deck:stage2]")

    def test_wide_tty_renders_wordmark_and_header(self) -> None:
        tty = _FakeTTY(True)
        rendered = brand.render_banner(
            "sensor-probe",
            "9-DOF Probe",
            width=80,
            stream=tty,
            env={},
        )
        lines = rendered.splitlines()
        self.assertEqual(len(lines), 7)
        self.assertEqual(tuple(lines[:6]), brand.WORDMARK_LINES)
        self.assertEqual(lines[6], "[ghost-deck:sensor-probe] 9-DOF Probe")

    def test_narrow_tty_falls_back_to_compact_single_line(self) -> None:
        tty = _FakeTTY(True)
        rendered = brand.render_banner(
            "sensor-probe",
            "9-DOF Probe",
            width=79,
            stream=tty,
            env={},
        )
        self.assertEqual(rendered, "[ghost-deck:sensor-probe] 9-DOF Probe")
        self.assertNotIn("██████", rendered)

    def test_terminal_width_uses_shutil_get_terminal_size(self) -> None:
        with mock.patch.object(
            shutil,
            "get_terminal_size",
            return_value=os.terminal_size((72, 24)),
        ):
            self.assertEqual(brand.get_terminal_width(), 72)
            tty = _FakeTTY(True)
            rendered = brand.render_banner("deck-server", "listening", stream=tty, env={})
            self.assertEqual(rendered, "[ghost-deck:deck-server] listening")

    def test_suppression_gates(self) -> None:
        tty = _FakeTTY(True)
        pipe = _FakeTTY(False)

        self.assertEqual(brand.render_banner("tool", "sub", width=100, stream=pipe, env={}), "")
        self.assertEqual(brand.render_banner("tool", "sub", width=100, stream=tty, quiet=True, env={}), "")
        self.assertEqual(brand.render_banner("tool", "sub", width=100, stream=tty, no_banner=True, env={}), "")
        self.assertEqual(brand.render_banner("tool", "sub", width=100, stream=tty, json_mode=True, env={}), "")
        self.assertEqual(
            brand.render_banner("tool", "sub", width=100, stream=tty, env={"GHOST_DECK_NO_BANNER": "1"}),
            "",
        )

    def test_print_banner_returns_boolean_and_writes_stream(self) -> None:
        tty = _FakeTTY(True)
        ok = brand.print_banner("deck-server", "up", width=80, stream=tty, env={})
        self.assertTrue(ok)
        self.assertIn("[ghost-deck:deck-server] up", tty.getvalue())

        pipe = _FakeTTY(False)
        ok_pipe = brand.print_banner("deck-server", "up", width=80, stream=pipe, env={})
        self.assertFalse(ok_pipe)
        self.assertEqual(pipe.getvalue(), "")

    def test_add_banner_args_is_idempotent(self) -> None:
        parser = argparse.ArgumentParser()
        brand.add_banner_args(parser)
        brand.add_banner_args(parser)
        args = parser.parse_args(["--quiet", "--no-banner"])
        self.assertTrue(args.quiet)
        self.assertTrue(args.no_banner)


class TestPosixShellHelperParity(unittest.TestCase):
    BRAND_SH = REPO_ROOT / "deck" / "brand.sh"

    def test_shell_scripts_pass_sh_syntax_check(self) -> None:
        scripts = [
            REPO_ROOT / "deck" / "brand.sh",
            REPO_ROOT / "boot" / "99-deck.sh",
            REPO_ROOT / "boot" / "stage2-service.sh",
            REPO_ROOT / "deck" / "deck_watchdog.sh",
            REPO_ROOT / "deck" / "launch_loggers.sh",
            REPO_ROOT / "deck" / "lab" / "wifi_motion_lab_ctl.sh",
        ]
        for script in scripts:
            proc = subprocess.run(["sh", "-n", str(script)], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, f"sh -n failed for {script}: {proc.stderr}")

    def test_shell_tag_matches_python_format(self) -> None:
        proc = subprocess.run(
            ["sh", "-c", f'. "{self.BRAND_SH}"; ghost_deck_tag stage2 "boot ok"'],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(proc.stdout.strip(), brand.format_status("stage2", "boot ok"))

    def test_shell_banner_suppressed_on_non_tty_and_env(self) -> None:
        proc = subprocess.run(
            ["sh", "-c", f'. "{self.BRAND_SH}"; ghost_deck_banner stage2 "ready"'],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(proc.stdout, "")

        env = dict(os.environ)
        env["GHOST_DECK_NO_BANNER"] = "1"
        env["COLUMNS"] = "100"
        pty_out = _run_in_pty(
            ["sh", "-c", f'. "{self.BRAND_SH}"; ghost_deck_banner stage2 "ready"'],
            env=env,
        )
        self.assertEqual(pty_out, "")

    def test_shell_banner_wide_and_narrow_parity_with_python(self) -> None:
        env_wide = dict(os.environ)
        env_wide.pop("GHOST_DECK_NO_BANNER", None)
        env_wide.pop("GHOST_DECK_QUIET", None)
        env_wide["COLUMNS"] = "80"
        wide_out = _run_in_pty(
            ["sh", "-c", f'. "{self.BRAND_SH}"; ghost_deck_banner stage2 "ready"'],
            env=env_wide,
        ).rstrip("\n")
        expected_wide = brand.render_banner("stage2", "ready", width=80, stream=_FakeTTY(True), env={})
        self.assertEqual(wide_out, expected_wide)

        env_narrow = dict(env_wide)
        env_narrow["COLUMNS"] = "60"
        narrow_out = _run_in_pty(
            ["sh", "-c", f'. "{self.BRAND_SH}"; ghost_deck_banner stage2 "ready"'],
            env=env_narrow,
        ).rstrip("\n")
        expected_narrow = brand.render_banner("stage2", "ready", width=60, stream=_FakeTTY(True), env={})
        self.assertEqual(narrow_out, expected_narrow)


class TestMigratedCliBehavior(unittest.TestCase):
    def test_sensor_probe_json_quiet_no_banner_and_piped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # --json must emit pure JSON with zero banner lines
            proc_json = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck" / "lab" / "sensor_probe" / "probe.py"),
                    "--sys-root",
                    tmp,
                    "--proc-root",
                    tmp,
                    "--dev-root",
                    tmp,
                    "--backend",
                    "sysfs",
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            payload = json.loads(proc_json.stdout)
            self.assertIn("sensors", payload)
            self.assertNotIn("██████", proc_json.stdout)

            # Piped human output uses [ghost-deck:sensor-probe] and zero wordmark lines
            proc_pipe = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck" / "lab" / "sensor_probe" / "probe.py"),
                    "--sys-root",
                    tmp,
                    "--proc-root",
                    tmp,
                    "--dev-root",
                    tmp,
                    "--backend",
                    "sysfs",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertNotIn("██████", proc_pipe.stdout)
            self.assertNotIn("===", proc_pipe.stdout)
            self.assertIn("[ghost-deck:sensor-probe]", proc_pipe.stdout)

            # --quiet emits zero stdout
            proc_quiet = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck" / "lab" / "sensor_probe" / "probe.py"),
                    "--sys-root",
                    tmp,
                    "--proc-root",
                    tmp,
                    "--dev-root",
                    tmp,
                    "--backend",
                    "sysfs",
                    "--quiet",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(proc_quiet.stdout, "")

    def test_wifi_motion_lab_summary_json_and_human(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = os.path.join(tmp, "state.json")
            events = os.path.join(tmp, "events.jsonl")
            proc_human = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck" / "lab" / "wifi_motion_lab.py"),
                    "--summary",
                    "--state-file",
                    state,
                    "--events-file",
                    events,
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("[ghost-deck:wifi-motion-lab]", proc_human.stdout)
            self.assertNotIn("===", proc_human.stdout)
            self.assertNotIn("██████", proc_human.stdout)

            proc_json = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck" / "lab" / "wifi_motion_lab.py"),
                    "--summary",
                    "--json",
                    "--state-file",
                    state,
                    "--events-file",
                    events,
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            parsed = json.loads(proc_json.stdout)
            self.assertIn("state", parsed)

    def test_gates_cli_accepts_quiet_and_no_banner(self) -> None:
        from deck.lab.gates import run_gates_cli

        def _eval(_args: argparse.Namespace) -> dict:
            return {
                "graduation_ready": True,
                "gates": [{"gate": 1, "name": "demo", "status": "PASS", "reason": "ok"}],
            }

        buf = io.StringIO()
        with mock.patch.object(sys, "stdout", buf):
            rc = run_gates_cli(
                description="demo",
                banner="RTL-LAB GATES",
                default_out_dir=Path("/tmp"),
                evaluate_fn=_eval,
                argv=["--no-banner"],
            )
        self.assertEqual(rc, 0)
        self.assertIn("[ghost-deck:rtl-lab-gates] graduation_ready=True", buf.getvalue())

        buf_q = io.StringIO()
        with mock.patch.object(sys, "stdout", buf_q):
            rc_q = run_gates_cli(
                description="demo",
                banner="RTL-LAB GATES",
                default_out_dir=Path("/tmp"),
                evaluate_fn=_eval,
                argv=["--quiet"],
            )
        self.assertEqual(rc_q, 0)
        self.assertEqual(buf_q.getvalue(), "")

    def test_no_adhoc_equals_or_bare_server_headers_remain(self) -> None:
        equals_rx = re.compile(r'["\']={3,}\s|\s={3,}["\']')
        bare_rx = re.compile(r'DECK SERVER (LISTENING ON|AUTH INIT FAILED)')
        for rel in (
            "deck/deck_server.py",
            "deck/lab/gates.py",
            "deck/lab/sensor_probe/probe.py",
            "deck/lab/sensor_probe/verify.py",
            "deck/lab/optical_probe/probe.py",
            "deck/lab/optical_probe/verify.py",
            "deck/lab/rf_room_map.py",
            "deck/lab/wifi_motion_lab.py",
            "boot/stage2-service.sh",
            "deck/atdrv.py",
            "deck/atdrv2.py",
        ):
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertIsNone(equals_rx.search(text), f"Equals-framed header found in {rel}")
            self.assertIsNone(bare_rx.search(text), f"Bare uppercase header found in {rel}")


if __name__ == "__main__":
    unittest.main()
