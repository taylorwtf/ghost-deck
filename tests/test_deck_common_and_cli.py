"""Unit tests for deck_common, lte_decode ring resolution, and atdrv --quick."""
import ast
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import atdrv  # noqa: E402
import deck_common  # noqa: E402
import lte_decode  # noqa: E402


class TestDeckCommon(unittest.TestCase):
    def test_evt_struct_size_arm64(self):
        self.assertEqual(deck_common.EVT.size, 24)

    def test_read_ev_valid_event(self):
        raw = deck_common.EVT.pack(1700000000, 123456, 3, 57, -1)
        ev = deck_common.read_ev(io.BytesIO(raw))
        self.assertEqual(ev, (3, 57, -1))

    def test_read_ev_short_or_empty(self):
        self.assertIsNone(deck_common.read_ev(io.BytesIO(b"")))
        self.assertIsNone(deck_common.read_ev(io.BytesIO(b"\x00" * 23)))

    def test_read_ev_none_from_nonblocking_stream(self):
        class NonBlockingEmpty:
            def read(self, n):
                return None

        self.assertIsNone(deck_common.read_ev(NonBlockingEmpty()))

    def test_open_node_reads_event(self):
        raw = deck_common.EVT.pack(42, 7, 1, 330, 1)
        with tempfile.NamedTemporaryFile(delete=False) as tf:
            tf.write(raw)
            path = tf.name
        try:
            with deck_common.open_node(path) as fh:
                self.assertEqual(deck_common.read_ev(fh), (1, 330, 1))
                self.assertIsNone(deck_common.read_ev(fh))
        finally:
            os.unlink(path)

    def test_emit_adds_default_timestamp_and_flushes(self):
        class TrackingStringIO(io.StringIO):
            def __init__(self):
                super().__init__()
                self.flushed = False

            def flush(self):
                self.flushed = True
                super().flush()

        buf = TrackingStringIO()
        rec = {"b": 2, "a": 1}
        deck_common.emit(buf, rec)
        self.assertTrue(buf.flushed)
        self.assertIn("ts", rec)
        line = buf.getvalue()
        self.assertTrue(line.endswith("\n"))
        parsed = json.loads(line)
        self.assertEqual(parsed["a"], 1)
        self.assertEqual(parsed["b"], 2)
        self.assertIsInstance(parsed["ts"], float)
        # Keys are sorted in JSON output
        self.assertLess(line.index('"a"'), line.index('"b"'))

    def test_emit_preserves_explicit_timestamp(self):
        buf = io.StringIO()
        deck_common.emit(buf, {"ts": 1234.5, "type": "init"})
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["ts"], 1234.5)
        self.assertEqual(parsed["type"], "init")


class TestLteDecodeRingResolution(unittest.TestCase):
    def test_default_ring(self):
        self.assertEqual(
            lte_decode.resolve_ring(cli_ring=None, env={}),
            "/root/deck/lte/ring",
        )

    def test_env_ring_overrides_default(self):
        self.assertEqual(
            lte_decode.resolve_ring(
                cli_ring=None,
                env={"LTE_RING": "/root/deck/ld_test_ring"},
            ),
            "/root/deck/ld_test_ring",
        )

    def test_cli_ring_overrides_env(self):
        self.assertEqual(
            lte_decode.resolve_ring(
                cli_ring="/tmp/cli_ring",
                env={"LTE_RING": "/root/deck/ld_test_ring"},
            ),
            "/tmp/cli_ring",
        )

    def test_parse_args_ring_and_once(self):
        args = lte_decode.parse_args(["--once", "--ring", "/root/deck/ld_test_ring"])
        self.assertTrue(args.once)
        self.assertEqual(args.ring, "/root/deck/ld_test_ring")

    def test_help_documents_ring_and_env(self):
        proc = subprocess.run(
            [sys.executable, os.path.join(DECK_DIR, "lte_decode.py"), "--help"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("--ring", proc.stdout)
        self.assertIn("LTE_RING", proc.stdout)


class TestAtdrvQuickSelection(unittest.TestCase):
    def test_default_command_selection(self):
        args = atdrv.parse_args([])
        self.assertFalse(args.quick)
        cmds = atdrv.select_commands(args.quick)
        self.assertEqual(cmds, atdrv.CMDS)
        self.assertEqual(len(cmds), 14)

    def test_quick_command_selection(self):
        args = atdrv.parse_args(["--quick"])
        self.assertTrue(args.quick)
        cmds = atdrv.select_commands(args.quick)
        self.assertEqual(cmds, ["AT", "ATI", "AT+CSQ", "AT+GSN"])


class TestDaemonCommonImports(unittest.TestCase):
    def _imports_from_deck_common(self, filename):
        path = os.path.join(DECK_DIR, filename)
        with open(path, "r", encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), filename=path)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "deck_common":
                for alias in node.names:
                    imported.add(alias.name)
        return imported

    def test_input_daemons_import_evdev_helpers(self):
        for fname in ("sensor_daemon.py", "talk_ptt.py"):
            self.assertEqual(
                self._imports_from_deck_common(fname),
                {"EVT", "open_node", "read_ev"},
            )

    def test_log_daemons_import_emit(self):
        for fname in ("gnss_log.py", "modem_log.py"):
            self.assertEqual(
                self._imports_from_deck_common(fname),
                {"emit"},
            )


if __name__ == "__main__":
    unittest.main()
