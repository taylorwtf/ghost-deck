"""Tests for shared stdlib terminal layout utility and tiered probe renderers."""

from __future__ import annotations

import ast
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from deck import terminal_layout as tl  # noqa: E402
from deck.lab import terminal_layout as lab_tl  # noqa: E402
from deck.lab import wifi_motion_lab as wml  # noqa: E402
from deck.lab.optical_probe import (  # noqa: E402
    OWNERSHIP_ANDROID_DAEMON_LOCKED,
    REASON_DAEMON_LOCKED,
    STATUS_STANDBY,
    UNVERIFIED_ON_DEVICE_ASSUMPTIONS,
    probe as optical_probe,
)
from deck.lab.sensor_probe import (  # noqa: E402
    STATUS_READY,
    STATUS_STANDBY_NO_HARDWARE,
    probe as sensor_probe,
)


def _sample_sensor_report() -> dict:
    return {
        "sysfs": {
            "mounted": True,
            "sys_root": "/sys",
            "reason": "mounted rw sysfs filesystem",
        },
        "android_bridge": {
            "status": "LIVE",
            "bridge_path": "/data/local/lab/sensor_bridge/sensors.json",
            "error": None,
        },
        "discovered_input_devices": [{"name": "bmi160-accel", "event": "/dev/input/event1"}],
        "discovered_sysfs_sensors": [{"name": "bmi160-accel"}],
        "discovered_iio_devices": [{"path": "/sys/bus/iio/devices/iio:device0"}],
        "sensors": {
            "accel": {
                "status": STATUS_READY,
                "source_kind": "iio",
                "scale": 0.002395,
                "scale_source": "sysfs_in_accel_scale",
                "iio_device_path": "/sys/bus/iio/devices/iio:device0/in_accel_x_raw",
                "evdev_path": None,
                "sysfs_enable_path": "/sys/class/sensors/bmi160-accel/enable",
                "bridge_path": None,
            },
            "gyro": {
                "status": STATUS_READY,
                "source_kind": "android_bridge",
                "scale": 1.0,
                "scale_source": "bridge_si_rad_s",
                "iio_device_path": None,
                "evdev_path": None,
                "sysfs_enable_path": None,
                "bridge_path": "/data/local/lab/sensor_bridge/sensors.json",
            },
            "mag": {
                "status": STATUS_READY,
                "source_kind": "evdev",
                "scale": 0.15,
                "scale_source": "datasheet_ak09911c",
                "iio_device_path": None,
                "evdev_path": "/dev/input/event3",
                "sysfs_enable_path": "/sys/class/sensors/ak09911c-mag/enable",
                "bridge_path": None,
            },
            "baro": {
                "status": STATUS_STANDBY_NO_HARDWARE,
                "source_kind": "none",
                "scale": 1.0,
                "scale_source": "uncalibrated",
                "iio_device_path": None,
                "evdev_path": None,
                "sysfs_enable_path": None,
                "bridge_path": None,
            },
        },
        "activation_test": [
            {
                "sensor_type": "accel",
                "enable_path": "/sys/class/sensors/bmi160-accel/enable",
                "enabled": True,
                "disabled": True,
                "error": None,
            }
        ],
    }


def _sample_wifi_summary() -> dict:
    return {
        "state": "MOTION",
        "link_status": "LIVE",
        "reason": "VARIANCE_EXCEEDED",
        "source": "signal_poll",
        "sensing_mode": "associated",
        "bssid": "aa:bb:cc:dd:ee:01",
        "roam_count": 2,
        "ambient_bssid_count": 7,
        "ts": "2026-12-20T18:15:30-0800",
        "age_s": 1.4,
        "stale": True,
        "rssi_dbm": -61.0,
        "ewma_dbm": -55.2,
        "variance": 6.42,
        "std_dbm": 2.53,
        "z_score": -3.14,
        "window_samples": 40,
        "short_window_samples": 20,
        "warmup_complete": True,
        "samples_total": 1280,
        "samples_live": 1274,
        "samples_dropped": 6,
        "drop_rate_pct": 0.47,
        "reconnect_count": 1,
        "recent_transitions": [
            {
                "ts": "2026-12-20T18:15:25-0800",
                "prev_state": "STATIONARY",
                "state": "MOTION",
                "reason": "VARIANCE_EXCEEDED",
                "rssi_dbm": -61.0,
                "variance": 6.42,
                "z_score": -3.14,
            },
            {
                "ts": "2026-12-20T18:14:10-0800",
                "prev_state": "WARMUP",
                "state": "STATIONARY",
                "reason": "BASELINE_STABLE",
                "rssi_dbm": -55.1,
                "variance": 0.41,
                "z_score": 0.12,
            },
        ],
    }


def _sample_optical_report() -> dict:
    return {
        "stage": "A",
        "ts": 1700000000.0,
        "status": STATUS_STANDBY,
        "reason": REASON_DAEMON_LOCKED,
        "ownership": {
            "status": STATUS_STANDBY,
            "reason": REASON_DAEMON_LOCKED,
            "ownership_class": OWNERSHIP_ANDROID_DAEMON_LOCKED,
            "recommended_backend": "camera2_bridge",
            "on_device_verified": False,
        },
        "dev_video": [{"path": "/dev/video0"}],
        "dev_media": [{"path": "/dev/media0"}],
        "sysfs_video4linux": [{"name": "msm_vidc_vdec"}],
        "dumpsys_media_camera": {
            "available": False,
            "error": "dumpsys binary unavailable inside chroot namespace",
        },
        "sysfs_leds": [
            {"name": "led:torch_0", "is_camera_flash_candidate": True},
            {"name": "lcd-backlight", "is_camera_flash_candidate": False},
        ],
        "camera_daemons": [{"name": "mm-qcamera-daemon", "pid": 512}],
        "unverified_on_device_assumptions": list(UNVERIFIED_ON_DEVICE_ASSUMPTIONS),
    }


class TestTerminalLayoutCore(unittest.TestCase):
    def test_stdlib_only_imports(self) -> None:
        layout_path = os.path.join(REPO_ROOT, "deck", "terminal_layout.py")
        with open(layout_path, "r", encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), filename=layout_path)

        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])

        stdlib_names = set(getattr(sys, "stdlib_module_names", ()))
        for mod in imported:
            self.assertIn(mod, stdlib_names, f"Non-stdlib import detected: {mod}")
        self.assertNotIn("subprocess", imported)

    def test_compatibility_shim_reexports_all_public_symbols(self) -> None:
        for name in tl.__all__:
            self.assertTrue(
                hasattr(lab_tl, name),
                f"deck.lab.terminal_layout shim missing exported symbol: {name}",
            )
            self.assertIs(
                getattr(lab_tl, name),
                getattr(tl, name),
                f"deck.lab.terminal_layout.{name} does not alias deck.terminal_layout.{name}",
            )

    def test_width_resolution_precedence_and_non_tty_fallback(self) -> None:
        with mock.patch.dict(os.environ, {"COLUMNS": "64"}, clear=False):
            with mock.patch(
                "deck.terminal_layout.shutil.get_terminal_size",
                return_value=os.terminal_size((120, 40)),
            ):
                # 1. Explicit width wins over COLUMNS and get_terminal_size
                self.assertEqual(tl.resolve_terminal_width(width=40), 40)
                # 2. COLUMNS wins over shutil.get_terminal_size when width is None
                self.assertEqual(tl.resolve_terminal_width(width=None), 64)

        # 3. Invalid/non-positive COLUMNS falls through to shutil.get_terminal_size
        with mock.patch.dict(os.environ, {"COLUMNS": "not-a-number"}, clear=False):
            with mock.patch(
                "deck.terminal_layout.shutil.get_terminal_size",
                return_value=os.terminal_size((100, 30)),
            ):
                self.assertEqual(tl.resolve_terminal_width(), 100)

        with mock.patch.dict(os.environ, {"COLUMNS": "0"}, clear=False):
            with mock.patch(
                "deck.terminal_layout.shutil.get_terminal_size",
                return_value=os.terminal_size((92, 30)),
            ):
                self.assertEqual(tl.resolve_terminal_width(), 92)

        # 4. Non-TTY fallback defaults to 80 when COLUMNS is unset and detection fails
        env_without_cols = dict(os.environ)
        env_without_cols.pop("COLUMNS", None)
        with mock.patch.dict(os.environ, env_without_cols, clear=True):
            with mock.patch(
                "deck.terminal_layout.shutil.get_terminal_size",
                side_effect=OSError("not a tty"),
            ):
                self.assertEqual(tl.resolve_terminal_width(), 80)

    def test_layout_tier_boundaries(self) -> None:
        self.assertEqual(tl.select_layout_tier(40), tl.TIER_NARROW)
        self.assertEqual(tl.select_layout_tier(59), tl.TIER_NARROW)
        self.assertEqual(tl.select_layout_tier(60), tl.TIER_COMPACT)
        self.assertEqual(tl.select_layout_tier(79), tl.TIER_COMPACT)
        self.assertEqual(tl.select_layout_tier(80), tl.TIER_WIDE)
        self.assertEqual(tl.select_layout_tier(120), tl.TIER_WIDE)

    def test_unicode_display_width_truncate_and_wrap(self) -> None:
        self.assertEqual(tl.display_width("abc"), 3)
        # CJK full-width characters take 2 cells each
        self.assertEqual(tl.display_width("計測"), 4)
        # Combining acute accent takes 0 cells
        self.assertEqual(tl.display_width("e\u0301"), 1)

        truncated = tl.truncate_text("計測デバイス状態確認", 7)
        self.assertLessEqual(tl.display_width(truncated), 7)
        self.assertTrue(truncated.endswith("..."))

        wrapped = tl.wrap_text("計測デバイス状態確認 /sys/bus/iio/devices/iio:device0", 12)
        self.assertTrue(wrapped)
        for line in wrapped:
            self.assertLessEqual(tl.display_width(line), 12)

    def test_cjk_width_one_preservation_vs_truncate(self) -> None:
        self.assertEqual(tl.wrap_text("中文", 1), ["中", "文"])
        self.assertEqual(tl._split_line_to_width("中文", 1), ["中", "文"])

        styled_cjk = tl.wrap_text("\x1b[32m中文\x1b[0m", 1)
        self.assertEqual([tl.strip_ansi(line) for line in styled_cjk], ["中", "文"])
        for line in styled_cjk:
            self.assertTrue(line.startswith("\x1b[32m"))
            self.assertTrue(line.endswith("\x1b[0m"))

        # truncate_text still enforces max_width strictly via ellipsis path
        self.assertLessEqual(tl.display_width(tl.truncate_text("中文", 1)), 1)
        self.assertEqual(tl.truncate_text("中文", 1), ".")
        self.assertEqual(tl.truncate_text("中文測試", 4), "...")

    def test_ansi_strip_width_truncate_pad_and_wrap(self) -> None:
        sgr_pass = "\x1b[32mPASS\x1b[0m"
        sgr_passed = "\x1b[32mPASSED\x1b[0m"

        self.assertEqual(tl.strip_ansi(sgr_pass), "PASS")
        self.assertEqual(tl.strip_ansi("plain"), "plain")
        self.assertEqual(tl.display_width(sgr_pass), 4)
        self.assertEqual(tl.display_width("\x1b[1;38;2;255;0;0m計測\x1b[0m"), 4)

        # Truncate: fits unchanged
        self.assertEqual(tl.truncate_text(sgr_pass, 6), sgr_pass)
        # Truncate: overflows -> 5 visible cells, ends with reset, no broken escape bytes
        trunc5 = tl.truncate_text(sgr_passed, 5)
        self.assertEqual(tl.display_width(trunc5), 5)
        self.assertEqual(tl.strip_ansi(trunc5), "PA...")
        self.assertTrue(trunc5.endswith("\x1b[0m"))
        self.assertNotIn("\x1b", tl.strip_ansi(trunc5))

        # Pad preserves visible width across alignments
        for align in ("left", "right", "center"):
            padded = tl.pad_text(sgr_pass, 8, align=align)
            self.assertEqual(tl.display_width(padded), 8)
            self.assertIn(sgr_pass, padded)

        # Wrap hard-split preserves width <= 4 and SGR continuity without splitting escapes
        wrapped = tl.wrap_text(sgr_passed, 4)
        self.assertEqual([tl.strip_ansi(line) for line in wrapped], ["PASS", "ED"])
        for line in wrapped:
            self.assertLessEqual(tl.display_width(line), 4)
            self.assertNotIn("\x1b", tl.strip_ansi(line))
            self.assertTrue(line.startswith("\x1b[32m"))
            self.assertTrue(line.endswith("\x1b[0m"))

        # Wrap by visible width: embedded ANSI escapes do not trigger premature breaks
        badges = "\x1b[32mOK\x1b[0m \x1b[33mWARN\x1b[0m"
        self.assertEqual(tl.wrap_text(badges, 10), [badges])

        # Multi-word styled wrap closes and reapplies SGR (including 24-bit RGB with 0 channel)
        rgb_phrase = "\x1b[38;2;255;0;0malpha beta gamma\x1b[0m"
        rgb_lines = tl.wrap_text(rgb_phrase, 10)
        self.assertEqual([tl.strip_ansi(line) for line in rgb_lines], ["alpha beta", "gamma"])
        for line in rgb_lines:
            self.assertLessEqual(tl.display_width(line), 10)
            self.assertTrue(line.startswith("\x1b[38;2;255;0;0m"))
            self.assertTrue(line.endswith("\x1b[0m"))

    def test_box_and_panel_unicode_ascii_and_narrow_fallback(self) -> None:
        class _DummyStream(io.StringIO):
            def __init__(self, enc: str) -> None:
                super().__init__()
                self._enc = enc

            @property
            def encoding(self) -> str:
                return self._enc

        utf8_stream = _DummyStream("utf-8")
        ascii_stream = _DummyStream("ascii")

        # Default UTF-8 box uses UNICODE_LIGHT matching README convention
        box_u = tl.render_box(
            ["\x1b[32mPASS\x1b[0m link ok", "second line"],
            width=30,
            title="STATUS",
            stream=utf8_stream,
        )
        self.assertTrue(box_u[0].startswith("┌"))
        self.assertTrue(box_u[0].endswith("┐"))
        self.assertTrue(box_u[-1].startswith("└"))
        self.assertTrue(box_u[-1].endswith("┘"))
        self.assertIn("STATUS", box_u[0])
        for line in box_u:
            self.assertEqual(tl.display_width(line), 30)

        # Automatic ASCII fallback when stream encoding is ASCII
        box_a = tl.render_box(["hello"], width=24, title="NODE", stream=ascii_stream)
        self.assertTrue(box_a[0].startswith("+"))
        self.assertTrue(box_a[0].endswith("+"))
        self.assertTrue(box_a[1].startswith("|"))
        self.assertTrue(box_a[-1].startswith("+"))
        for line in box_a:
            self.assertEqual(tl.display_width(line), 24)

        # Explicit overrides: ascii_only=True on UTF-8 stream, style=UNICODE_DOUBLE on ASCII stream
        forced_ascii = tl.render_box(["ok"], width=20, ascii_only=True, stream=utf8_stream)
        self.assertTrue(forced_ascii[0].startswith("+"))
        forced_double = tl.render_box(
            ["ok"],
            width=20,
            style=tl.UNICODE_DOUBLE,
            stream=ascii_stream,
        )
        self.assertTrue(forced_double[0].startswith("╔"))
        self.assertTrue(forced_double[-1].startswith("╚"))

        # Multi-section panel with horizontal dividers (README 68-column style)
        panel_u = tl.render_panel(
            [["ANDROID HOST", "LineageOS 18.1"], ["CHROOT /data/local/linux", "Ubuntu 22.04"]],
            width=68,
            padding=2,
            stream=utf8_stream,
        )
        self.assertTrue(panel_u[0].startswith("┌"))
        self.assertTrue(any(line.startswith("├") and line.endswith("┤") for line in panel_u))
        self.assertTrue(panel_u[-1].startswith("└"))
        for line in panel_u:
            self.assertEqual(tl.display_width(line), 68)

        # Panel ASCII fallback
        panel_a = tl.render_panel(
            [["sec1"], ["sec2"]],
            width=20,
            ascii_only=True,
        )
        self.assertEqual(panel_a[0], "+" + "-" * 18 + "+")
        self.assertEqual(panel_a[2], "+" + "-" * 18 + "+")
        self.assertEqual(panel_a[-1], "+" + "-" * 18 + "+")

        # Narrow width degradation never exceeds target width
        for narrow_w in (1, 2, 3, 4, 6, 10):
            for rendered in (
                tl.render_box(["alpha beta"], width=narrow_w, title="T", stream=utf8_stream),
                tl.render_panel([["a"], ["b"]], width=narrow_w, title="P", stream=utf8_stream),
            ):
                self.assertTrue(rendered)
                for line in rendered:
                    self.assertLessEqual(
                        tl.display_width(line),
                        narrow_w,
                        f"Box/panel overflowed width={narrow_w}: {line!r}",
                    )

    def test_wide_table_column_overflow_and_fallback(self) -> None:
        cols = [tl.TableColumn(key=f"c{i}", header=f"H{i}", min_width=1) for i in range(35)]
        rows = [{f"c{i}": f"v{i}" for i in range(35)}]

        # _allocate_column_widths enforces sum(widths) + gap*(n-1) <= total_width
        gap = 1
        widths = tl._allocate_column_widths(cols, rows, total_width=60, gap=gap)
        self.assertEqual(len(widths), 35)
        self.assertLessEqual(sum(widths) + gap * (len(cols) - 1), 60)

        # render_table automatically falls back to stacked render_kv_cards and never exceeds 60
        rendered = tl.render_table(cols, rows, width=60)
        self.assertTrue(rendered)
        self.assertEqual(rendered[0], "[v0]")
        for line in rendered:
            self.assertLessEqual(
                tl.display_width(line),
                60,
                f"35-col table overflowed width=60: {line!r}",
            )

    def test_wrap_text_equal_indent_and_edge_cases(self) -> None:
        # Equal indents at half the viewport must not double-subtract indent width
        lines = tl.wrap_text(
            "abcdefghijklmno",
            10,
            initial_indent="     ",
            subsequent_indent="     ",
        )
        self.assertEqual(lines, ["     abcde", "     fghij", "     klmno"])

        # Equal 4-col indent at width=20 leaves 16 content columns per line
        wrapped_20 = tl.wrap_text(
            "alpha beta gamma delta epsilon",
            20,
            initial_indent="    ",
            subsequent_indent="    ",
        )
        self.assertEqual(wrapped_20[0], "    alpha beta gamma")
        for line in wrapped_20:
            self.assertLessEqual(tl.display_width(line), 20)

        # Indents at or above width are clamped cleanly without collapsing
        self.assertEqual(
            tl.wrap_text("abcdef", 4, initial_indent="    ", subsequent_indent="    "),
            ["abcd", "ef"],
        )
        self.assertEqual(
            tl.wrap_text("abcdef", 4, initial_indent="      ", subsequent_indent="      "),
            ["abcd", "ef"],
        )

        # Combining-mark indent with len(indent) >= w but display_width(indent) < w
        comb_ind = "e\u0301e\u0301"  # len=4, display_width=2
        comb_lines = tl.wrap_text(
            "abcd",
            4,
            initial_indent=comb_ind,
            subsequent_indent=comb_ind,
        )
        self.assertEqual(comb_lines, [comb_ind + "ab", comb_ind + "cd"])
        for line in comb_lines:
            self.assertLessEqual(tl.display_width(line), 4)

        # Tab indents expand before width clamping
        self.assertEqual(
            tl.wrap_text("abcdef", 6, initial_indent="\t", subsequent_indent="\t"),
            ["abcdef"],
        )
        tab_ind_lines = tl.wrap_text(
            "abcdefgh",
            12,
            initial_indent="\t",
            subsequent_indent="\t",
        )
        self.assertEqual(tab_ind_lines, ["        abcd", "        efgh"])
        for line in tab_ind_lines:
            self.assertNotIn("\t", line)
            self.assertLessEqual(tl.display_width(line), 12)

        # Narrow render_kv_section and render_kv_cards use full width after equal indents
        kv_lines = tl.render_kv_section(
            [("very_long_section_key_name", "alpha beta gamma delta")],
            width=24,
            indent="  ",
        )
        # Key line + wrapped value with 4-col indent (20 content cols available)
        self.assertIn("    alpha beta gamma", kv_lines)
        for line in kv_lines:
            self.assertLessEqual(tl.display_width(line), 24)

        card_lines = tl.render_kv_cards(
            [("CARD", [("very_long_field_key_name", "alpha beta gamma delta")])],
            width=24,
        )
        self.assertIn("    alpha beta gamma", card_lines)
        for line in card_lines:
            self.assertLessEqual(tl.display_width(line), 24)

    def test_ansi_tab_expansion_in_boxes_panels_and_primitives(self) -> None:
        # ANSI-styled box with tabs matches plain box width and visible alignment
        plain_box = tl.render_box(["A\tB"], width=20, ascii_only=True)
        ansi_box = tl.render_box(["\x1b[32mA\tB\x1b[0m"], width=20, ascii_only=True)
        self.assertEqual([tl.strip_ansi(line) for line in ansi_box], plain_box)
        for line in ansi_box:
            self.assertNotIn("\t", line)
            self.assertEqual(tl.display_width(line), 20)

        # Multi-section panel with tabs in ANSI lines
        plain_panel = tl.render_panel([["K\tV"], ["X\tY"]], width=20, ascii_only=True)
        ansi_panel = tl.render_panel(
            [["\x1b[36mK\tV\x1b[0m"], ["\x1b[33mX\tY\x1b[0m"]],
            width=20,
            ascii_only=True,
        )
        self.assertEqual([tl.strip_ansi(line) for line in ansi_panel], plain_panel)
        for line in ansi_panel:
            self.assertNotIn("\t", line)
            self.assertEqual(tl.display_width(line), 20)

        # truncate_text and pad_text expand tabs using visible columns
        trunc_tab = tl.truncate_text("\x1b[32mA\tB\x1b[0m", 6)
        self.assertNotIn("\t", trunc_tab)
        self.assertEqual(tl.display_width(trunc_tab), 6)
        self.assertEqual(tl.strip_ansi(trunc_tab), "A  ...")

        pad_tab = tl.pad_text("\x1b[32mA\tB\x1b[0m", 12)
        self.assertNotIn("\t", pad_tab)
        self.assertEqual(tl.display_width(pad_tab), 12)
        self.assertEqual(tl.strip_ansi(pad_tab), "A       B   ")

    def test_sgr_reset_isolation_in_truncate_pad_box_titles_and_tables(self) -> None:
        # Unclosed SGR in non-truncating truncate_text gets closed
        unclosed = "\x1b[31mALERT"
        self.assertEqual(tl.truncate_text(unclosed, 10), "\x1b[31mALERT\x1b[0m")

        # Already-closed SGR must not gain duplicate resets
        closed = "\x1b[32mPASS\x1b[0m"
        self.assertEqual(tl.truncate_text(closed, 10), closed)
        self.assertEqual(tl.pad_text(closed, 8, align="left"), closed + "    ")
        self.assertEqual(tl.pad_text(closed, 8, align="right"), "    " + closed)

        # pad_text closes unclosed SGR before padding spaces
        self.assertEqual(
            tl.pad_text(unclosed, 8, align="left"),
            "\x1b[31mALERT\x1b[0m   ",
        )
        self.assertEqual(
            tl.pad_text(unclosed, 8, align="right"),
            "   \x1b[31mALERT\x1b[0m",
        )
        self.assertEqual(
            tl.pad_text(unclosed, 9, align="center"),
            "  \x1b[31mALERT\x1b[0m  ",
        )

        # Box and panel titles with unclosed SGR do not leak into border characters
        for rendered in (
            tl.render_box(["ok"], width=20, title="\x1b[31mALERT", ascii_only=True),
            tl.render_panel([["ok"]], width=20, title="\x1b[31mALERT", ascii_only=True),
        ):
            top = rendered[0]
            self.assertEqual(tl.display_width(top), 20)
            self.assertIn("\x1b[31mALERT\x1b[0m", top)
            active: list[str] = []
            tl._advance_sgr_state(active, top)
            self.assertEqual(active, [])

        # Non-wrapped render_table cells with unclosed SGR do not leak into next column
        cols = [
            tl.TableColumn(key="status", header="STATUS", min_width=6, wrap=False),
            tl.TableColumn(key="detail", header="DETAIL", min_width=6, wrap=False),
        ]
        rows = [{"status": "\x1b[31mFAIL", "detail": "plain"}]
        table_lines = tl.render_table(cols, rows, width=80)
        data_row = table_lines[2]
        self.assertIn("\x1b[31mFAIL\x1b[0m", data_row)
        prefix_before_detail = data_row.split("plain")[0]
        active_before_detail: list[str] = []
        tl._advance_sgr_state(active_before_detail, prefix_before_detail)
        self.assertEqual(active_before_detail, [])

    def test_zero_width_mn_me_marks_and_clustering(self) -> None:
        marks = ("\ufe0e", "\ufe0f", "\u20dd", "\u034f")
        for mark in marks:
            self.assertEqual(tl.char_width(mark), 0)
            cluster = "A" + mark
            self.assertEqual(tl.display_width(cluster), 1)
            self.assertEqual(tl.display_width("\x1b[32m" + cluster + "\x1b[0m"), 1)
            # Mark stays attached to base glyph during tokenization and slicing
            tokens = list(tl._iter_ansi_tokens(cluster + "B"))
            self.assertEqual(tokens, [(False, cluster, 1), (False, "B", 1)])
            self.assertEqual(tl.wrap_text(cluster + "B", 1), [cluster, "B"])
            self.assertEqual(
                tl.wrap_text("\x1b[32m" + cluster + "B\x1b[0m", 1),
                ["\x1b[32m" + cluster + "\x1b[0m", "\x1b[32mB\x1b[0m"],
            )
            self.assertEqual(tl.pad_text(cluster, 4), cluster + "   ")
            self.assertEqual(tl.display_width(tl.pad_text(cluster, 4)), 4)

        # Leading combining marks with no base character emit as zero-width tokens safely
        leading = "\ufe0f\u20ddA\ufe0e"
        self.assertEqual(
            list(tl._iter_ansi_tokens(leading)),
            [(False, "\ufe0f", 0), (False, "\u20dd", 0), (False, "A\ufe0e", 1)],
        )
        self.assertEqual(tl.display_width(leading), 1)
        self.assertEqual(tl.wrap_text(leading, 1), [leading])
        self.assertEqual(tl.truncate_text(leading, 1), leading)
        self.assertEqual(tl.pad_text(leading, 3), leading + "  ")

    def test_render_banner_tab_expansion_all_tiers(self) -> None:
        # Wide tier (80): fits after tab expansion with zero raw tabs
        wide_fit = tl.render_banner("A\tB", width=80)
        self.assertEqual(len(wide_fit), 1)
        self.assertNotIn("\t", wide_fit[0])
        self.assertEqual(wide_fit[0], "=== A   B ===")
        self.assertLessEqual(tl.display_width(wide_fit[0]), 80)

        # Wide tier (80): would appear to fit unexpanded, must fall back/wrap after expansion
        wide_overflow = tl.render_banner("\t\t" + ("X" * 62), width=80)
        self.assertTrue(wide_overflow)
        for line in wide_overflow:
            self.assertNotIn("\t", line)
            self.assertLessEqual(tl.display_width(line), 80)

        # Compact tier (60): framed fits, unframed fits, and wrap fallback
        compact_fit = tl.render_banner("A\tB", width=60)
        self.assertEqual(compact_fit, ["== A    B =="])
        self.assertNotIn("\t", compact_fit[0])
        self.assertLessEqual(tl.display_width(compact_fit[0]), 60)

        compact_unframed = tl.render_banner("\t" + ("Y" * 50), width=60)
        self.assertEqual(len(compact_unframed), 1)
        self.assertNotIn("\t", compact_unframed[0])
        self.assertEqual(tl.display_width(compact_unframed[0]), 58)

        compact_overflow = tl.render_banner("A\t\t" + ("Z" * 48), width=60)
        self.assertGreater(len(compact_overflow), 1)
        for line in compact_overflow:
            self.assertNotIn("\t", line)
            self.assertLessEqual(tl.display_width(line), 60)

        # Narrow tier (40) and ANSI-styled tabbed title
        narrow_tab = tl.render_banner("\x1b[32mA\tB\x1b[0m", width=40)
        for line in narrow_tab:
            self.assertNotIn("\t", line)
            self.assertLessEqual(tl.display_width(line), 40)

    def test_render_kv_section_and_cards_tab_expansion_and_alignment(self) -> None:
        # Narrow render_kv_section: inline fits after expansion with zero raw tabs
        narrow_fit = tl.render_kv_section([("k", "a\tb")], width=30)
        self.assertEqual(narrow_fit, ["k: a    b"])
        self.assertNotIn("\t", narrow_fit[0])
        self.assertLessEqual(tl.display_width(narrow_fit[0]), 30)

        # Narrow render_kv_section: raw tabs would overflow width=30 if unexpanded
        narrow_overflow = tl.render_kv_section([("k", "\t\t\t1234567890")], width=30)
        self.assertTrue(narrow_overflow)
        for line in narrow_overflow:
            self.assertNotIn("\t", line)
            self.assertLessEqual(tl.display_width(line), 30)

        # Narrow render_kv_section: oversized tabbed indent clamps sub_indent cleanly
        narrow_big_ind = tl.render_kv_section(
            [("key", "alpha beta gamma delta")],
            width=30,
            indent="\t\t\t\t",
        )
        self.assertTrue(narrow_big_ind)
        for line in narrow_big_ind:
            self.assertNotIn("\t", line)
            self.assertLessEqual(tl.display_width(line), 30)

        # Wide & compact render_kv_section: tabbed indent aligns continuation lines
        long_val = "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu"
        for width in (60, 80):
            rendered = tl.render_kv_section(
                [("status", long_val)],
                width=width,
                indent="\t",
            )
            self.assertGreaterEqual(len(rendered), 2)
            for line in rendered:
                self.assertNotIn("\t", line)
                self.assertLessEqual(tl.display_width(line), width)
            first_val_col = rendered[0].index("alpha")
            cont_leading = len(rendered[1]) - len(rendered[1].lstrip(" "))
            self.assertEqual(cont_leading, first_val_col)

        # Wide render_kv_section: tabbed key and tabbed separator align continuation lines
        sep_rendered = tl.render_kv_section(
            [("a\tb", long_val)],
            width=80,
            separator=":\t",
        )
        self.assertGreaterEqual(len(sep_rendered), 2)
        for line in sep_rendered:
            self.assertNotIn("\t", line)
            self.assertLessEqual(tl.display_width(line), 80)
        first_val_col = sep_rendered[0].index("alpha")
        cont_leading = len(sep_rendered[1]) - len(sep_rendered[1].lstrip(" "))
        self.assertEqual(cont_leading, first_val_col)

        # Wide render_kv_section: oversized tabbed indent clamps val_indent cleanly
        wide_big_ind = tl.render_kv_section(
            [("key", long_val)],
            width=80,
            indent="\t" * 10,
        )
        self.assertTrue(wide_big_ind)
        for line in wide_big_ind:
            self.assertNotIn("\t", line)
            self.assertLessEqual(tl.display_width(line), 80)

        # render_kv_cards: inline fits and overflow fallback never emit raw tabs or overflow
        cards_fit = tl.render_kv_cards([("CARD", [("k", "a\tb")])], width=30)
        self.assertEqual(cards_fit, ["[CARD]", "  k: a  b"])
        for line in cards_fit:
            self.assertNotIn("\t", line)
            self.assertLessEqual(tl.display_width(line), 30)

        cards_overflow = tl.render_kv_cards(
            [("CARD", [("k", "\t\t\t1234567890"), ("a\tb", "alpha beta gamma delta")])],
            width=30,
        )
        self.assertTrue(cards_overflow)
        for line in cards_overflow:
            self.assertNotIn("\t", line)
            self.assertLessEqual(tl.display_width(line), 30)

    def test_wrap_text_wide_unicode_word_boundaries_and_indents(self) -> None:
        # 2-cell CJK strings wrap at word boundaries instead of splitting mid-word
        self.assertEqual(
            tl.wrap_text("日本語 テスト 文字列", 10),
            ["日本語", "テスト", "文字列"],
        )
        self.assertEqual(tl.wrap_text("中文 測試", 6), ["中文", "測試"])

        # Emoji words wrap cleanly at word boundaries
        emoji_lines = tl.wrap_text("🚀 launch 🔥 probe 📡 scan", 10)
        self.assertEqual(emoji_lines, ["🚀 launch", "🔥 probe", "📡 scan"])
        for line in emoji_lines:
            self.assertLessEqual(tl.display_width(line), 10)

        # Wide Unicode indents are measured by display width, not len()
        wide_ind_lines = tl.wrap_text(
            "alpha beta gamma",
            10,
            initial_indent="中 ",
            subsequent_indent="🚀 ",
        )
        self.assertEqual(wide_ind_lines, ["中 alpha", "🚀 beta", "🚀 gamma"])
        for line in wide_ind_lines:
            self.assertLessEqual(tl.display_width(line), 10)

        # Width-1 preservation keeps 2-cell glyphs intact on empty lines
        self.assertEqual(tl.wrap_text("中文", 1), ["中", "文"])
        self.assertEqual(tl.wrap_text("🚀🔥", 1), ["🚀", "🔥"])

    def _assert_lines_clean(self, lines: list[str], max_width: int) -> None:
        for line in lines:
            self.assertNotIn("\n", line, f"Embedded LF in rendered line: {line!r}")
            self.assertNotIn("\r", line, f"Embedded CR in rendered line: {line!r}")
            self.assertLessEqual(
                tl.display_width(line),
                max_width,
                f"Line exceeded width={max_width}: {line!r}",
            )
            active: list[str] = []
            tl._advance_sgr_state(active, line)
            self.assertEqual(active, [], f"Unclosed SGR in rendered line: {line!r}")

    def test_single_line_flattening_in_truncate_pad_boxes_panels_and_tables(self) -> None:
        # \r\n collapses into a single space rather than two
        self.assertEqual(tl.truncate_text("a\r\nb\nc\rd", 20), "a b c d")
        self.assertEqual(tl.pad_text("a\r\nb", 6), "a b   ")

        # render_box and render_panel top borders stay single-line with aligned corners
        for rendered in (
            tl.render_box(["ok"], width=24, title="TOP\nSUB", ascii_only=True),
            tl.render_box(["ok"], width=24, title="TOP\r\nSUB", ascii_only=True),
            tl.render_panel([["ok"]], width=24, title="TOP\nSUB", ascii_only=True),
        ):
            self._assert_lines_clean(rendered, 24)
            self.assertEqual(tl.display_width(rendered[0]), 24)
            self.assertTrue(rendered[0].startswith("+"))
            self.assertTrue(rendered[0].endswith("+"))
            self.assertIn("TOP SUB", rendered[0])

        # render_table with wrap=False multiline cells and multiline headers keeps row alignment
        cols = [
            tl.TableColumn(key="name", header="COL\n1", min_width=6, wrap=False),
            tl.TableColumn(key="val", header="VAL", min_width=6, wrap=False),
        ]
        rows = [{"name": "a\r\nb", "val": "x\ny"}]
        table_lines = tl.render_table(cols, rows, width=80)
        self._assert_lines_clean(table_lines, 80)
        self.assertEqual(len(table_lines), 3)
        self.assertIn("COL 1", table_lines[0])
        self.assertIn("a b", table_lines[2])
        self.assertIn("x y", table_lines[2])

    def test_render_banner_flattens_newlines_and_closes_sgr(self) -> None:
        # Wide tier flattens multiline title
        wide_ml = tl.render_banner("LINE1\r\nLINE2", width=80)
        self._assert_lines_clean(wide_ml, 80)
        self.assertEqual(wide_ml, ["=== LINE1 LINE2 ==="])

        # Wide tier closes SGR before trailing fill_char so borders stay unstyled
        wide_sgr = tl.render_banner("\x1b[31mALERT", width=80)
        self._assert_lines_clean(wide_sgr, 80)
        self.assertEqual(wide_sgr, ["=== \x1b[31mALERT\x1b[0m ==="])

        # Wide tier fallback to compact_title flattens and closes SGR
        wide_compact = tl.render_banner(
            "X" * 80,
            width=80,
            compact_title="\x1b[33mSHORT\nTITLE",
        )
        self._assert_lines_clean(wide_compact, 80)
        self.assertEqual(wide_compact, ["== \x1b[33mSHORT TITLE\x1b[0m =="])

        # Compact tier framed and unframed paths
        compact_framed = tl.render_banner("LONG", width=65, compact_title="\x1b[36mA\nB")
        self._assert_lines_clean(compact_framed, 65)
        self.assertEqual(compact_framed, ["== \x1b[36mA B\x1b[0m =="])

        unframed_title = "\x1b[35m" + ("Z" * 62)
        compact_unframed = tl.render_banner(unframed_title, width=65)
        self._assert_lines_clean(compact_unframed, 65)
        self.assertEqual(compact_unframed, [unframed_title + "\x1b[0m"])

        # Already-closed SGR must not gain duplicate reset
        closed = "\x1b[32mOK\x1b[0m"
        self.assertEqual(tl.render_banner(closed, width=80), [f"=== {closed} ==="])

    def test_narrow_kv_section_kv_cards_and_table_multiline_and_sgr_isolation(self) -> None:
        # Narrow render_kv_section: multiline value (even without spaces) uses wrap_text indentation
        kv_ml = tl.render_kv_section(
            [("note", "line1\nline2"), ("k1\nk2", "a\r\nb")],
            width=40,
        )
        self._assert_lines_clean(kv_ml, 40)
        self.assertEqual(kv_ml, ["note: line1", "  line2", "k1 k2: a", "  b"])

        # Narrow render_kv_section: inline fast path closes unclosed SGR without duplicating closed SGR
        kv_sgr = tl.render_kv_section(
            [("status", "\x1b[31mFAIL"), ("ok", "\x1b[32mPASS\x1b[0m")],
            width=40,
        )
        self._assert_lines_clean(kv_sgr, 40)
        self.assertEqual(
            kv_sgr,
            ["status: \x1b[31mFAIL\x1b[0m", "ok: \x1b[32mPASS\x1b[0m"],
        )

        # render_kv_cards: multiline values preserve 4-space continuation indent, SGR isolated
        cards = tl.render_kv_cards(
            [
                (
                    "\x1b[36mNODE\n01",
                    [
                        ("msg", "alpha\nbeta"),
                        ("status", "\x1b[33mWARN"),
                        ("ok", "\x1b[32mPASS\x1b[0m"),
                    ],
                )
            ],
            width=40,
        )
        self._assert_lines_clean(cards, 40)
        self.assertEqual(
            cards,
            [
                "[\x1b[36mNODE 01\x1b[0m]",
                "  msg: alpha",
                "    beta",
                "  status: \x1b[33mWARN\x1b[0m",
                "  ok: \x1b[32mPASS\x1b[0m",
            ],
        )

        # Narrow render_table delegates to render_kv_cards and preserves indentation + SGR closure
        cols = [
            tl.TableColumn(key="id", header="ID"),
            tl.TableColumn(key="msg", header="MSG"),
            tl.TableColumn(key="st", header="ST"),
        ]
        rows = [{"id": "n1", "msg": "row1\nrow2", "st": "\x1b[31mERR"}]
        narrow_tbl = tl.render_table(cols, rows, width=40)
        self._assert_lines_clean(narrow_tbl, 40)
        self.assertEqual(
            narrow_tbl,
            [
                "[n1]",
                "  MSG: row1",
                "    row2",
                "  ST: \x1b[31mERR\x1b[0m",
            ],
        )

    def test_wrap_text_closes_sgr_in_indents_and_empty_or_whitespace_lines(self) -> None:
        # Unclosed SGR in initial_indent and subsequent_indent on normal wrapped text
        wrapped = tl.wrap_text(
            "alpha beta gamma",
            12,
            initial_indent="\x1b[32m> ",
            subsequent_indent="\x1b[33m| ",
        )
        self._assert_lines_clean(wrapped, 12)
        self.assertEqual(
            wrapped,
            ["\x1b[32m> alpha beta\x1b[0m", "\x1b[33m| gamma\x1b[0m"],
        )

        # Whitespace-only and ANSI-only paragraphs with unclosed SGR in initial_indent
        ws_lines = tl.wrap_text("   ", 10, initial_indent="\x1b[32m> ")
        self._assert_lines_clean(ws_lines, 10)
        ansi_only_lines = tl.wrap_text("\x1b[31m", 10, initial_indent="\x1b[32m> ")
        self._assert_lines_clean(ansi_only_lines, 10)

        # Empty paragraphs in wrap_text close unclosed SGR in initial/subsequent indents
        empty_single = tl.wrap_text("", 10, initial_indent="\x1b[32m> ")
        self._assert_lines_clean(empty_single, 10)
        self.assertEqual(empty_single, ["\x1b[32m>\x1b[0m"])

        empty_mid = tl.wrap_text(
            "a\n\nb",
            10,
            initial_indent="\x1b[32m> ",
            subsequent_indent="\x1b[33m| ",
        )
        self._assert_lines_clean(empty_mid, 10)
        self.assertEqual(
            empty_mid,
            ["\x1b[32m> a\x1b[0m", "\x1b[33m|\x1b[0m", "\x1b[33m| b\x1b[0m"],
        )

        # Hard-split long word with unclosed SGR in indents
        hard_split = tl.wrap_text(
            "abcdefghijklmno",
            8,
            initial_indent="\x1b[32m> ",
            subsequent_indent="\x1b[33m| ",
        )
        self._assert_lines_clean(hard_split, 8)
        self.assertEqual(
            hard_split,
            [
                "\x1b[32m> abcdef\x1b[0m",
                "\x1b[33m| ghijkl\x1b[0m",
                "\x1b[33m| mno\x1b[0m",
            ],
        )

        # Already-closed SGR in initial_indent does not gain duplicate resets
        already_closed = tl.wrap_text("hi", 10, initial_indent="\x1b[32m> \x1b[0m")
        self.assertEqual(already_closed, ["\x1b[32m> \x1b[0mhi"])


class TestProbeFormatterWidthCompliance(unittest.TestCase):
    def _assert_all_lines_fit(self, output: str, max_width: int, label: str) -> None:
        lines = output.splitlines()
        self.assertTrue(lines, f"{label}: expected non-empty output")
        for idx, line in enumerate(lines, start=1):
            w = tl.display_width(line)
            self.assertLessEqual(
                w,
                max_width,
                f"{label} (width={max_width}) line {idx} overflowed ({w} cols): {line!r}",
            )

    def test_sensor_probe_inventory_all_tiers(self) -> None:
        report = _sample_sensor_report()
        for w in (40, 60, 79, 80, 120):
            rendered = sensor_probe.format_inventory_table(report, width=w)
            self._assert_all_lines_fit(rendered, w, "sensor_probe")
            # Deterministic output
            self.assertEqual(rendered, sensor_probe.format_inventory_table(report, width=w))
            self.assertIn("accel", rendered)
            self.assertIn("baro", rendered)

        # Narrow tier (< 60) uses stacked key-value cards
        narrow = sensor_probe.format_inventory_table(report, width=40)
        self.assertIn("[accel]", narrow)
        self.assertNotIn("SENSOR ", narrow)

        # Compact (60-79) and Wide (>= 80) render aligned tables with headers
        compact = sensor_probe.format_inventory_table(report, width=60)
        self.assertIn("SENSOR", compact)
        self.assertIn("STATUS", compact)

        wide = sensor_probe.format_inventory_table(report, width=80)
        self.assertIn("android brg : LIVE", wide)
        self.assertIn("android_bridge", wide)
        self.assertIn("SENSOR", wide)

    def test_wifi_motion_summary_all_tiers(self) -> None:
        summary = _sample_wifi_summary()
        for w in (40, 60, 79, 80, 120):
            rendered = wml.format_summary(summary, width=w)
            self._assert_all_lines_fit(rendered, w, "wifi_motion_lab")
            self.assertEqual(rendered, wml.format_summary(summary, width=w))
            self.assertIn("MOTION", rendered)
            self.assertIn("aa:bb:cc:dd:ee:01", rendered)

        # Narrow tier (< 60) uses stacked key-value fields and transition cards
        narrow = wml.format_summary(summary, width=40)
        self.assertIn("BSSID: aa:bb:cc:dd:ee:01", narrow)
        self.assertIn("[STATIONARY -> MOTION]", narrow)

        # Wide tier (>= 80) preserves aligned summary labels
        wide = wml.format_summary(summary, width=80)
        self.assertIn("Wi-Fi Motion Lab Summary", wide)
        self.assertIn("Roams: 2", wide)

    def test_optical_probe_report_all_tiers(self) -> None:
        report = _sample_optical_report()
        for w in (40, 60, 79, 80, 120):
            rendered = optical_probe.format_report_table(report, width=w)
            self._assert_all_lines_fit(rendered, w, "optical_probe")
            self.assertEqual(rendered, optical_probe.format_report_table(report, width=w))
            self.assertIn("camera2_bridge", rendered)

        # Narrow tier (< 60) adapts banner below 60 columns
        narrow = optical_probe.format_report_table(report, width=40)
        self.assertIn("Stage A Optical Probe", narrow)


class TestCliEnvAndJsonInvariance(unittest.TestCase):
    def test_cli_columns_env_and_json_invariance(self) -> None:
        td = tempfile.mkdtemp(prefix="term_layout_cli_")
        self.addCleanup(shutil.rmtree, td, True)

        sys_root = os.path.join(td, "sys")
        proc_root = os.path.join(td, "proc")
        dev_root = os.path.join(td, "dev")
        os.makedirs(sys_root, exist_ok=True)
        os.makedirs(proc_root, exist_ok=True)
        os.makedirs(dev_root, exist_ok=True)

        state_file = os.path.join(td, "wifi_state.json")
        events_file = os.path.join(td, "wifi_events.jsonl")

        base_env = dict(os.environ)
        base_env.pop("PYTHONPATH", None)

        cases = [
            (
                "sensor_probe",
                [
                    sys.executable,
                    os.path.join(REPO_ROOT, "deck", "lab", "sensor_probe", "probe.py"),
                    "--sys-root",
                    sys_root,
                    "--proc-root",
                    proc_root,
                    "--dev-root",
                    dev_root,
                    "--backend",
                    "sysfs",
                ],
                ("ts",),
            ),
            (
                "wifi_motion_lab",
                [
                    sys.executable,
                    os.path.join(REPO_ROOT, "deck", "lab", "wifi_motion_lab.py"),
                    "--summary",
                    "--state-file",
                    state_file,
                    "--events-file",
                    events_file,
                ],
                (),
            ),
            (
                "optical_probe",
                [
                    sys.executable,
                    os.path.join(REPO_ROOT, "deck", "lab", "optical_probe", "probe.py"),
                    "--dev-root",
                    dev_root,
                    "--sys-root",
                    sys_root,
                    "--proc-root",
                    proc_root,
                ],
                ("ts",),
            ),
        ]

        for name, cmd, volatile_keys in cases:
            # Verify text mode respects COLUMNS=40
            env_40 = dict(base_env, COLUMNS="40")
            cp_text = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                env=env_40,
                check=True,
            )
            for line in cp_text.stdout.splitlines():
                self.assertLessEqual(
                    tl.display_width(line),
                    40,
                    f"{name} CLI text overflowed COLUMNS=40: {line!r}",
                )

            # Verify --json output is valid and invariant across COLUMNS=40 vs COLUMNS=120
            env_120 = dict(base_env, COLUMNS="120")
            cp_json_40 = subprocess.run(
                cmd + ["--json"],
                capture_output=True,
                text=True,
                env=env_40,
                check=True,
            )
            cp_json_120 = subprocess.run(
                cmd + ["--json"],
                capture_output=True,
                text=True,
                env=env_120,
                check=True,
            )
            parsed_40 = json.loads(cp_json_40.stdout)
            parsed_120 = json.loads(cp_json_120.stdout)
            for k in volatile_keys:
                parsed_40.pop(k, None)
                parsed_120.pop(k, None)
            self.assertEqual(
                parsed_40,
                parsed_120,
                f"{name} --json output differed across terminal widths",
            )


if __name__ == "__main__":
    unittest.main()
