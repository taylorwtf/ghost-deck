"""Unit and integration tests for deck/brand.py, docs/cli-branding.md, and
top-level interactive CLI entrypoint banner adoption.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import pty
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

from deck import brand


class _FakeTTY(io.StringIO):
    def __init__(self, tty: bool = True) -> None:
        super().__init__()
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


def _run_in_pty(cmd: list[str], *, env: dict[str, str], timeout: float = 10.0) -> tuple[int, str]:
    """Execute ``cmd`` attached to a real PTY slave so stdout.isatty() is True."""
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
        import time

        deadline = time.monotonic() + timeout
        while True:
            remaining = max(0.05, deadline - time.monotonic())
            rlist, _, _ = select.select([master_fd], [], [], min(0.2, remaining))
            if rlist:
                try:
                    data = os.read(master_fd, 4096)
                except OSError:
                    break
                if not data:
                    break
                chunks.append(data)
            elif proc.poll() is not None:
                # Drain any trailing bytes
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
            elif time.monotonic() >= deadline:
                proc.kill()
                break

        rc = proc.wait(timeout=5.0)
        return rc, b"".join(chunks).decode("utf-8", errors="replace").replace("\r\n", "\n")
    finally:
        if slave_fd >= 0:
            try:
                os.close(slave_fd)
            except OSError:
                pass
        try:
            os.close(master_fd)
        except OSError:
            pass


class TestWordmarkAndDocs(unittest.TestCase):
    def test_wordmark_matches_readme_verbatim(self) -> None:
        readme_lines = (REPO_ROOT / "README.md").read_text(encoding="utf-8").splitlines()
        self.assertEqual(tuple(readme_lines[3:9]), brand.WORDMARK_LINES)
        self.assertEqual(len(brand.WORDMARK_LINES), 6)

    def test_wordmark_utf8_monospace_bounds(self) -> None:
        for idx, line in enumerate(brand.WORDMARK_LINES, start=1):
            col_w = brand.display_width(line)
            self.assertLessEqual(
                col_w,
                brand.MAX_BANNER_COLUMNS,
                f"wordmark line {idx} exceeded {brand.MAX_BANNER_COLUMNS} cols: {col_w}",
            )
            self.assertLessEqual(col_w, 79)

    def test_docs_cli_branding_contract_exists(self) -> None:
        doc_path = REPO_ROOT / "docs" / "cli-branding.md"
        self.assertTrue(doc_path.is_file(), "docs/cli-branding.md must exist")
        content = doc_path.read_text(encoding="utf-8")
        self.assertIn(brand.WORDMARK, content)
        self.assertIn("[ghost-deck:<tool>]", content)
        self.assertIn("GHOST DECK :: [ghost-deck:<tool>]", content)
        for token in ("--json", "--quiet", "--no-banner", "GHOST_DECK_NO_BANNER=1"):
            self.assertIn(token, content)


class TestBrandHelper(unittest.TestCase):
    def test_format_tag_normalization(self) -> None:
        self.assertEqual(brand.format_tag("deck_server"), "[ghost-deck:deck-server]")
        self.assertEqual(brand.format_tag("RTL-LAB GATES"), "[ghost-deck:rtl-lab-gates]")
        self.assertEqual(brand.format_tag("  optical/probe "), "[ghost-deck:optical-probe]")
        self.assertEqual(brand.format_tag("   "), "[ghost-deck:cli]")

    def test_wide_tty_renders_wordmark_and_header_within_79_cols(self) -> None:
        stream = _FakeTTY(True)
        out = brand.render_banner(
            "sensor-probe",
            "9-DOF & Barometer Hardware Feasibility Probe with an intentionally very long subtitle for clamping",
            stream=stream,
            width=80,
            environ={},
        )
        lines = out.splitlines()
        self.assertEqual(len(lines), 7)
        self.assertEqual(tuple(lines[:6]), brand.WORDMARK_LINES)
        self.assertTrue(lines[6].startswith("[ghost-deck:sensor-probe] "))
        for line in lines:
            self.assertLessEqual(brand.display_width(line), 79)

    def test_narrow_tty_falls_back_to_compact_single_line(self) -> None:
        stream = _FakeTTY(True)
        for width in (79, 60, 40, 24, 10, 3):
            out = brand.render_banner(
                "sensor-probe",
                "9-DOF & Barometer Hardware Feasibility Probe",
                stream=stream,
                width=width,
                environ={},
            )
            lines = out.splitlines()
            self.assertEqual(len(lines), 1, f"expected compact single-line at width={width}")
            self.assertLessEqual(
                brand.display_width(lines[0]),
                min(width, 79),
                f"compact banner overflowed width={width}: {lines[0]!r}",
            )
            if width >= 40:
                self.assertIn("GHOST DECK :: [ghost-deck:sensor-probe]", lines[0])

    def test_width_detection_from_columns_env(self) -> None:
        stream = _FakeTTY(True)
        self.assertEqual(brand.get_terminal_width(stream, environ={"COLUMNS": "64"}), 64)
        self.assertEqual(brand.get_terminal_width(stream, environ={"COLUMNS": "120"}), 120)

        out_79 = brand.render_banner("deck-server", stream=stream, environ={"COLUMNS": "79"})
        self.assertEqual(len(out_79.splitlines()), 1)
        self.assertNotIn("██████╗", out_79)

        out_80 = brand.render_banner("deck-server", stream=stream, environ={"COLUMNS": "80"})
        self.assertEqual(len(out_80.splitlines()), 7)
        self.assertIn("██████╗", out_80)

    def test_width_detection_falls_back_without_subprocesses(self) -> None:
        stream = _FakeTTY(True)
        with mock.patch("shutil.get_terminal_size", return_value=os.terminal_size((92, 24))):
            self.assertEqual(brand.get_terminal_width(stream, environ={"COLUMNS": "invalid"}), 92)

    def test_non_tty_suppression(self) -> None:
        pipe_stream = _FakeTTY(False)
        self.assertTrue(brand.is_banner_suppressed(stream=pipe_stream, environ={}))
        self.assertEqual(brand.render_banner("deck-server", stream=pipe_stream, environ={}), "")
        self.assertFalse(brand.print_banner("deck-server", stream=pipe_stream, environ={}))
        self.assertEqual(pipe_stream.getvalue(), "")

        plain_sio = io.StringIO()
        self.assertFalse(brand.print_banner("deck-server", stream=plain_sio, environ={}))
        self.assertEqual(plain_sio.getvalue(), "")

    def test_flag_and_env_suppression_overrides(self) -> None:
        tty = _FakeTTY(True)
        self.assertEqual(brand.render_banner("sensor-probe", stream=tty, json_mode=True, environ={}), "")
        self.assertEqual(brand.render_banner("sensor-probe", stream=tty, quiet=True, environ={}), "")
        self.assertEqual(brand.render_banner("sensor-probe", stream=tty, no_banner=True, environ={}), "")

        for val in ("1", "true", "TRUE", "yes", "on"):
            self.assertEqual(
                brand.render_banner("sensor-probe", stream=tty, environ={brand.NO_BANNER_ENV: val}),
                "",
                f"expected suppression for {brand.NO_BANNER_ENV}={val!r}",
            )

        for val in ("", "0", "false", "no", "off"):
            rendered = brand.render_banner(
                "sensor-probe",
                stream=tty,
                width=80,
                environ={brand.NO_BANNER_ENV: val},
            )
            self.assertIn("██████╗", rendered)

    def test_print_banner_writes_and_returns_true_on_tty(self) -> None:
        tty = _FakeTTY(True)
        wrote = brand.print_banner("deck-server", "listening on 127.0.0.1:8400", stream=tty, width=80, environ={})
        self.assertTrue(wrote)
        out = tty.getvalue()
        self.assertIn(brand.WORDMARK, out)
        self.assertIn("[ghost-deck:deck-server] listening on 127.0.0.1:8400", out)

    def test_add_banner_args_idempotent_and_conflict_safe(self) -> None:
        parser = argparse.ArgumentParser()
        parser.add_argument("-q", "--custom-q", action="store_true")
        brand.add_banner_args(parser)
        brand.add_banner_args(parser)
        args = parser.parse_args(["--quiet", "--no-banner"])
        self.assertTrue(args.quiet)
        self.assertTrue(args.no_banner)


class TestEntrypointAdoption(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.mkdtemp(prefix="ghost_deck_brand_")
        self.addCleanup(shutil.rmtree, self.td, True)
        self.sys_root = os.path.join(self.td, "sys")
        self.proc_root = os.path.join(self.td, "proc")
        self.dev_root = os.path.join(self.td, "dev")
        os.makedirs(self.sys_root, exist_ok=True)
        os.makedirs(self.proc_root, exist_ok=True)
        os.makedirs(self.dev_root, exist_ok=True)
        self.base_env = {k: v for k, v in os.environ.items() if k != brand.NO_BANNER_ENV}

    def test_deck_server_startup_banner_tty_and_suppression(self) -> None:
        from deck import deck_server

        tty = _FakeTTY(True)
        with mock.patch.dict(os.environ, {"COLUMNS": "80"}, clear=False):
            os.environ.pop(brand.NO_BANNER_ENV, None)
            deck_server.emit_startup_banner("127.0.0.1", 8400, stream=tty)
        self.assertIn(brand.WORDMARK, tty.getvalue())
        self.assertIn("[ghost-deck:deck-server] listening on 127.0.0.1:8400", tty.getvalue())
        self.assertIn("DECK SERVER LISTENING ON 127.0.0.1:8400", tty.getvalue())

        tty_no_banner = _FakeTTY(True)
        deck_server.emit_startup_banner("127.0.0.1", 8400, no_banner=True, stream=tty_no_banner)
        self.assertNotIn("██████╗", tty_no_banner.getvalue())
        self.assertIn("DECK SERVER LISTENING ON 127.0.0.1:8400", tty_no_banner.getvalue())

        tty_quiet = _FakeTTY(True)
        deck_server.emit_startup_banner("127.0.0.1", 8400, quiet=True, stream=tty_quiet)
        self.assertEqual(tty_quiet.getvalue(), "")

        pipe = _FakeTTY(False)
        deck_server.emit_startup_banner("127.0.0.1", 8400, stream=pipe)
        self.assertNotIn("██████╗", pipe.getvalue())
        self.assertIn("DECK SERVER LISTENING ON 127.0.0.1:8400", pipe.getvalue())

    def test_interactive_lab_clis_tty_wide_narrow_and_suppressed(self) -> None:
        wifi_state = os.path.join(self.td, "wifi_state.json")
        wifi_events = os.path.join(self.td, "wifi_events.jsonl")
        rf_state = os.path.join(self.td, "rf_state.json")
        rf_base = os.path.join(self.td, "rf_base.json")

        cases = [
            (
                "sensor-probe",
                [
                    sys.executable,
                    str(REPO_ROOT / "deck" / "lab" / "sensor_probe" / "probe.py"),
                    "--sys-root",
                    self.sys_root,
                    "--proc-root",
                    self.proc_root,
                    "--dev-root",
                    self.dev_root,
                    "--backend",
                    "sysfs",
                ],
            ),
            (
                "optical-probe",
                [
                    sys.executable,
                    str(REPO_ROOT / "deck" / "lab" / "optical_probe" / "probe.py"),
                    "--dev-root",
                    self.dev_root,
                    "--sys-root",
                    self.sys_root,
                    "--proc-root",
                    self.proc_root,
                ],
            ),
            (
                "wifi-motion-lab",
                [
                    sys.executable,
                    str(REPO_ROOT / "deck" / "lab" / "wifi_motion_lab.py"),
                    "--summary",
                    "--state-file",
                    wifi_state,
                    "--events-file",
                    wifi_events,
                ],
            ),
            (
                "rf-room-map",
                [
                    sys.executable,
                    str(REPO_ROOT / "deck" / "lab" / "rf_room_map.py"),
                    "--summary",
                    "--state-file",
                    rf_state,
                    "--baseline-file",
                    rf_base,
                ],
            ),
        ]

        for slug, cmd in cases:
            # Wide TTY (>= 80) emits 6-line wordmark + [ghost-deck:<slug>]
            rc, pty_wide = _run_in_pty(cmd, env={**self.base_env, "COLUMNS": "80"})
            self.assertEqual(rc, 0, f"{slug} wide PTY failed: {pty_wide}")
            self.assertIn(brand.WORDMARK, pty_wide, f"{slug} missing wordmark on 80-col TTY")
            self.assertIn(f"[ghost-deck:{slug}]", pty_wide)

            # Narrow TTY (< 80) emits compact header, not wordmark
            rc, pty_narrow = _run_in_pty(cmd, env={**self.base_env, "COLUMNS": "60"})
            self.assertEqual(rc, 0, f"{slug} narrow PTY failed: {pty_narrow}")
            self.assertNotIn("██████╗", pty_narrow, f"{slug} emitted wordmark on 60-col TTY")
            self.assertIn(f"GHOST DECK :: [ghost-deck:{slug}]", pty_narrow)

            # Suppression flags on TTY suppress banner completely
            for flag in ("--no-banner", "--quiet"):
                rc, pty_sup = _run_in_pty(cmd + [flag], env={**self.base_env, "COLUMNS": "80"})
                self.assertEqual(rc, 0)
                self.assertNotIn("██████╗", pty_sup, f"{slug} {flag} leaked wordmark")
                self.assertNotIn(f"[ghost-deck:{slug}]", pty_sup, f"{slug} {flag} leaked header")

            # GHOST_DECK_NO_BANNER=1 on TTY suppresses banner
            rc, pty_env = _run_in_pty(
                cmd,
                env={**self.base_env, "COLUMNS": "80", brand.NO_BANNER_ENV: "1"},
            )
            self.assertEqual(rc, 0)
            self.assertNotIn("██████╗", pty_env)

            # Non-TTY pipe suppresses banner
            cp_pipe = subprocess.run(cmd, capture_output=True, text=True, env={**self.base_env, "COLUMNS": "80"}, check=True)
            self.assertNotIn("██████╗", cp_pipe.stdout)
            self.assertNotIn(f"[ghost-deck:{slug}]", cp_pipe.stdout)

            # --json produces clean JSON with zero banner output
            cp_json = subprocess.run(cmd + ["--json"], capture_output=True, text=True, env={**self.base_env, "COLUMNS": "80"}, check=True)
            parsed = json.loads(cp_json.stdout)
            self.assertIsInstance(parsed, dict)

    def test_gates_cli_tty_and_suppression(self) -> None:
        from deck.lab.gates import run_gates_cli

        def _eval(_args: argparse.Namespace) -> dict:
            return {
                "out_dir": self.td,
                "graduation_ready": True,
                "gates": [{"gate": 1, "name": "smoke", "status": "PASS", "reason": "ok"}],
            }

        # Interactive TTY wide
        tty_out = _FakeTTY(True)
        with mock.patch("sys.stdout", tty_out), mock.patch.dict(os.environ, {"COLUMNS": "80"}, clear=False):
            os.environ.pop(brand.NO_BANNER_ENV, None)
            rc = run_gates_cli(
                description="test gates",
                banner="RTL-LAB GATES",
                default_out_dir=Path(self.td),
                evaluate_fn=_eval,
                argv=[],
            )
        self.assertEqual(rc, 0)
        self.assertIn(brand.WORDMARK, tty_out.getvalue())
        self.assertIn("[ghost-deck:rtl-lab-gates] graduation_ready=True", tty_out.getvalue())

        # --no-banner on TTY
        tty_nb = _FakeTTY(True)
        with mock.patch("sys.stdout", tty_nb), mock.patch.dict(os.environ, {"COLUMNS": "80"}, clear=False):
            rc = run_gates_cli(
                description="test gates",
                banner="RTL-LAB GATES",
                default_out_dir=Path(self.td),
                evaluate_fn=_eval,
                argv=["--no-banner"],
            )
        self.assertEqual(rc, 0)
        self.assertNotIn("██████╗", tty_nb.getvalue())
        self.assertIn("[ghost-deck:rtl-lab-gates] graduation_ready=True", tty_nb.getvalue())

        # --json on TTY emits pure JSON
        tty_json = _FakeTTY(True)
        with mock.patch("sys.stdout", tty_json), mock.patch.dict(os.environ, {"COLUMNS": "80"}, clear=False):
            rc = run_gates_cli(
                description="test gates",
                banner="RTL-LAB GATES",
                default_out_dir=Path(self.td),
                evaluate_fn=_eval,
                argv=["--json"],
            )
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(tty_json.getvalue())["graduation_ready"])

    def test_stage2_service_banner_alignment_and_suppression(self) -> None:
        stage2_path = REPO_ROOT / "boot" / "stage2-service.sh"
        # Syntax check under POSIX sh
        subprocess.run(["sh", "-n", str(stage2_path)], check=True)

        script = (
            f'DECK_STAGE2_LIB_ONLY=1 . "{stage2_path}"; '
            'STAGE2_NO_EXEC_LOG=1; STAGE2_MOUNT_ONLY=1; '
            'KMSG=""; DECK_BOOT_LIB=""; '
            'stage2_log() { printf "%s\\n" "$1"; }; '
            'stage2_main "$@"'
        )

        # Default emits [ghost-deck:stage2] banner
        cp_default = subprocess.run(
            ["sh", "-c", script, "_"],
            capture_output=True,
            text=True,
            env=self.base_env,
        )
        self.assertIn("[ghost-deck:stage2] stage2 service ", cp_default.stdout)
        self.assertNotIn("==== stage2 service", cp_default.stdout)

        # GHOST_DECK_NO_BANNER=1 suppresses startup banner
        cp_env = subprocess.run(
            ["sh", "-c", script, "_"],
            capture_output=True,
            text=True,
            env={**self.base_env, brand.NO_BANNER_ENV: "1"},
        )
        self.assertNotIn("[ghost-deck:stage2] stage2 service", cp_env.stdout)

        # --no-banner / --quiet suppress startup banner
        for flag in ("--no-banner", "--quiet"):
            cp_flag = subprocess.run(
                ["sh", "-c", script, "_", flag],
                capture_output=True,
                text=True,
                env=self.base_env,
            )
            self.assertNotIn("[ghost-deck:stage2] stage2 service", cp_flag.stdout)


if __name__ == "__main__":
    unittest.main()
