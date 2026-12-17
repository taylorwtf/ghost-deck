#!/usr/bin/env python3
"""Unit tests for hardened deck/deck_supervisor.py and consolidated boot contracts."""

import importlib.util
import io
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SUPERVISOR_PATH = REPO_ROOT / "deck" / "deck_supervisor.py"
BOOT_99_PATH = REPO_ROOT / "boot" / "99-deck.sh"
STAGE2_PATH = REPO_ROOT / "boot" / "stage2-service.sh"
WATCHDOG_PATH = REPO_ROOT / "deck" / "deck_watchdog.sh"
DECK_CYCLE_PATH = REPO_ROOT / "deck" / "deck_cycle.py"


def load_supervisor():
    spec = importlib.util.spec_from_file_location("deck_supervisor", SUPERVISOR_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def make_fake_proc_entry(proc_root, pid, argv):
    pid_dir = Path(proc_root) / str(pid)
    pid_dir.mkdir(parents=True, exist_ok=True)
    raw = b"\x00".join(a.encode("utf-8") for a in argv) + b"\x00"
    (pid_dir / "cmdline").write_bytes(raw)


class FakeProc:
    def __init__(self, pid):
        self.pid = pid


class TestDeckSupervisorTrust(unittest.TestCase):
    def setUp(self):
        self.sup = load_supervisor()
        self.uid = os.getuid()
        self.tmp = tempfile.TemporaryDirectory(prefix="deck_sup_test_")
        self.root = Path(self.tmp.name)
        self.deck = self.root / "deck"
        self.deck.mkdir(mode=0o700)
        os.chmod(self.deck, 0o700)

    def tearDown(self):
        # Ensure temp dirs are writable for cleanup
        for dirpath, _dirnames, _filenames in os.walk(self.root):
            try:
                os.chmod(dirpath, 0o700)
            except OSError:
                pass
        self.tmp.cleanup()

    def _write_script(self, rel_path, mode=0o700):
        target = self.deck / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(target.parent, 0o700)
        target.write_text("#!/usr/bin/env python3\nprint('ok')\n", encoding="utf-8")
        os.chmod(target, mode)
        return str(target)

    def test_valid_script_and_nested_script_pass(self):
        s1 = self._write_script("deck_server.py", 0o700)
        ok, err = self.sup.verify_trusted_script(s1, expected_uid=self.uid, base_dir=str(self.deck))
        self.assertTrue(ok, err)

        s2 = self._write_script("lte/lte_watch.py", 0o755)
        ok, err = self.sup.verify_trusted_script(s2, expected_uid=self.uid, base_dir=str(self.deck))
        self.assertTrue(ok, err)

    def test_non_root_rejected_by_default_uid_zero(self):
        if self.uid == 0:
            self.skipTest("Running as uid 0; non-root default uid check skipped")
        s1 = self._write_script("deck_server.py", 0o700)
        ok, err = self.sup.verify_trusted_script(s1)
        self.assertFalse(ok)
        self.assertIn("expected 0", err)

    def test_symlink_script_rejected(self):
        real = self._write_script("real.py", 0o700)
        sym = self.deck / "sym.py"
        sym.symlink_to(real)
        ok, err = self.sup.verify_trusted_script(str(sym), expected_uid=self.uid, base_dir=str(self.deck))
        self.assertFalse(ok)
        self.assertIn("symlink", err)

    def test_symlink_parent_and_intermediate_dir_rejected(self):
        real_sub = self.deck / "real_lte"
        real_sub.mkdir(mode=0o700)
        os.chmod(real_sub, 0o700)
        (real_sub / "lte_watch.py").write_text("# ok\n", encoding="utf-8")
        os.chmod(real_sub / "lte_watch.py", 0o700)

        sym_sub = self.deck / "lte"
        sym_sub.symlink_to(real_sub)
        ok, err = self.sup.verify_trusted_script(
            str(sym_sub / "lte_watch.py"), expected_uid=self.uid, base_dir=str(self.deck)
        )
        self.assertFalse(ok)
        self.assertIn("symlink", err)

    def test_group_and_world_writable_scripts_rejected(self):
        for bad_mode in (0o770, 0o720, 0o702, 0o777, 0o660, 0o666):
            s = self._write_script(f"bad_{bad_mode:o}.py", bad_mode)
            ok, err = self.sup.verify_trusted_script(s, expected_uid=self.uid, base_dir=str(self.deck))
            self.assertFalse(ok, f"mode {bad_mode:o} should be rejected")
            self.assertIn("unsafe mode", err)

    def test_group_and_world_writable_parent_dir_rejected(self):
        s = self._write_script("lte/lte_watch.py", 0o700)
        for bad_mode in (0o770, 0o702, 0o777):
            os.chmod(self.deck / "lte", bad_mode)
            ok, err = self.sup.verify_trusted_script(s, expected_uid=self.uid, base_dir=str(self.deck))
            self.assertFalse(ok, f"parent mode {bad_mode:o} should be rejected")
            self.assertIn("unsafe mode", err)
        os.chmod(self.deck / "lte", 0o700)

        # Also catch untrusted base_dir even when immediate parent is 0700
        os.chmod(self.deck, 0o777)
        ok, err = self.sup.verify_trusted_script(s, expected_uid=self.uid, base_dir=str(self.deck))
        self.assertFalse(ok)
        self.assertIn("unsafe mode", err)

    def test_missing_script_and_directory_as_script_rejected(self):
        ok, err = self.sup.verify_trusted_script(
            str(self.deck / "missing.py"), expected_uid=self.uid, base_dir=str(self.deck)
        )
        self.assertFalse(ok)
        self.assertIn("does not exist", err)

        sub = self.deck / "dir_as_script.py"
        sub.mkdir(mode=0o700)
        os.chmod(sub, 0o700)
        ok, err = self.sup.verify_trusted_script(
            str(sub), expected_uid=self.uid, base_dir=str(self.deck)
        )
        self.assertFalse(ok)
        self.assertIn("not a regular file", err)

    def test_log_file_trust_checks_and_stderr_fallback(self):
        log_dir = self.deck / "logs"
        log_dir.mkdir(mode=0o700)
        os.chmod(log_dir, 0o700)
        log_file = log_dir / "deck.log"

        # Non-existent log in trusted dir passes
        ok, err = self.sup.verify_trusted_log(str(log_file), expected_uid=self.uid)
        self.assertTrue(ok, err)

        # Writing creates 0600 log and succeeds
        stderr_buf = io.StringIO()
        wrote_file = self.sup.log_msg(
            "[SUP] test line",
            deck_dir=str(self.deck),
            log_dir=str(log_dir),
            log_path=str(log_file),
            expected_uid=self.uid,
            stderr_stream=stderr_buf,
        )
        self.assertTrue(wrote_file)
        self.assertEqual(stderr_buf.getvalue(), "")
        self.assertIn("[SUP] test line", log_file.read_text(encoding="utf-8"))
        self.assertEqual(stat.S_IMODE(os.lstat(log_file).st_mode) & 0o022, 0)

        # Symlinked log rejected and falls back to stderr
        sym_log = log_dir / "sym.log"
        sym_log.symlink_to(log_file)
        ok, err = self.sup.verify_trusted_log(str(sym_log), expected_uid=self.uid)
        self.assertFalse(ok)
        self.assertIn("symlink", err)

        stderr_buf = io.StringIO()
        wrote_file = self.sup.log_msg(
            "[SUP] fallback line",
            deck_dir=str(self.deck),
            log_dir=str(log_dir),
            log_path=str(sym_log),
            expected_uid=self.uid,
            stderr_stream=stderr_buf,
        )
        self.assertFalse(wrote_file)
        self.assertIn("[SUP] fallback line", stderr_buf.getvalue())

        # World-writable log rejected
        os.chmod(log_file, 0o666)
        ok, err = self.sup.verify_trusted_log(str(log_file), expected_uid=self.uid)
        self.assertFalse(ok)
        self.assertIn("unsafe mode", err)

    def test_legacy_ble_poll_refusal_without_execution(self):
        legacy = self.root / "legacy_ble_poll.sh"
        legacy.write_text("#!/bin/sh\necho legacy\n", encoding="utf-8")
        os.chmod(legacy, 0o700)

        missing_new = str(self.deck / "ble_poll.sh")
        ok, err = self.sup.check_ble_poll_target(
            missing_new, legacy_ble=str(legacy), expected_uid=self.uid, base_dir=str(self.deck)
        )
        self.assertFalse(ok)
        self.assertIn("migrate to", err)
        self.assertIn("refusing to execute", err)

        # Once migrated and 0700, it passes
        migrated = self._write_script("ble_poll.sh", 0o700)
        ok, err = self.sup.check_ble_poll_target(
            migrated, legacy_ble=str(legacy), expected_uid=self.uid, base_dir=str(self.deck)
        )
        self.assertTrue(ok, err)


class TestDeckSupervisorRegistryAndProcMatching(unittest.TestCase):
    def setUp(self):
        self.sup = load_supervisor()
        self.uid = os.getuid()
        self.tmp = tempfile.TemporaryDirectory(prefix="deck_sup_proc_")
        self.root = Path(self.tmp.name)
        self.proc_root = self.root / "proc"
        self.proc_root.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_canonical_registry_covers_all_required_daemons_and_paths_exist(self):
        expected_python = {
            "deck_server.py",
            "rf_collector.py",
            "rf_watchdog.py",
            "lte/lte_watch.py",
            "lte_decode.py",
            "modem_log.py",
            "gnss_log.py",
            "usb_pull.py",
            "talk_ptt.py",
        }
        actual_python = {
            e["rel_path"] for e in self.sup.DAEMON_REGISTRY if e["kind"] == "python"
        }
        self.assertEqual(actual_python, expected_python)

        # Every Python daemon in the registry must exist in repo deck/
        for rel in actual_python:
            repo_script = REPO_ROOT / "deck" / rel
            self.assertTrue(repo_script.is_file(), f"Missing daemon in repo: {repo_script}")

        # Optional ble_poll.sh and com.local.deckkiosk are registered
        shell_entries = [e for e in self.sup.DAEMON_REGISTRY if e["kind"] == "shell"]
        self.assertEqual([e["rel_path"] for e in shell_entries], ["ble_poll.sh"])

        kiosk_entries = [e for e in self.sup.DAEMON_REGISTRY if e["kind"] == "kiosk"]
        self.assertEqual([e["package"] for e in kiosk_entries], ["com.local.deckkiosk"])

        # Default log path must be /root/deck/logs/deck.log, never /data/local/deck.log
        self.assertEqual(self.sup.LOG, "/root/deck/logs/deck.log")

    def test_proc_cmdline_matching_rejects_sh_c_wrappers(self):
        py_entry = {"name": "lte_watch", "kind": "python", "rel_path": "lte/lte_watch.py"}
        ble_entry = {"name": "ble_poll", "kind": "shell", "rel_path": "ble_poll.sh"}
        kiosk_entry = {"name": "deckkiosk", "kind": "kiosk", "package": "com.local.deckkiosk"}

        # Populate fake /proc with sh -c wrappers and similar-prefix decoys
        make_fake_proc_entry(
            self.proc_root, 100,
            ["/bin/sh", "-c", "/usr/bin/python3 -u /root/deck/lte/lte_watch.py"],
        )
        make_fake_proc_entry(
            self.proc_root, 101,
            ["sh", "-c", "chroot /data/local/linux /usr/bin/python3 -u /root/deck/lte/lte_watch.py"],
        )
        make_fake_proc_entry(
            self.proc_root, 102,
            ["/usr/bin/python3", "-u", "/root/deck/lte/lte_watch.py.bak"],
        )
        make_fake_proc_entry(
            self.proc_root, 103,
            ["/bin/sh", "-c", "/system/bin/sh /root/deck/ble_poll.sh"],
        )
        make_fake_proc_entry(
            self.proc_root, 104,
            ["/bin/sh", "-c", "am start -n com.local.deckkiosk/.MainActivity"],
        )
        make_fake_proc_entry(
            self.proc_root, 105,
            ["/system/bin/am", "start", "-n", "com.local.deckkiosk/.MainActivity"],
        )

        self.assertFalse(self.sup.is_daemon_alive(py_entry, proc_root=str(self.proc_root)))
        self.assertFalse(self.sup.is_daemon_alive(ble_entry, proc_root=str(self.proc_root)))
        self.assertFalse(self.sup.is_daemon_alive(kiosk_entry, proc_root=str(self.proc_root)))

        # Now add real processes
        make_fake_proc_entry(
            self.proc_root, 200,
            ["/usr/bin/python3", "-u", "/root/deck/lte/lte_watch.py"],
        )
        make_fake_proc_entry(
            self.proc_root, 201,
            ["/system/bin/sh", "/root/deck/ble_poll.sh"],
        )
        make_fake_proc_entry(
            self.proc_root, 202,
            ["com.local.deckkiosk"],
        )

        self.assertTrue(self.sup.is_daemon_alive(py_entry, proc_root=str(self.proc_root)))
        self.assertTrue(self.sup.is_daemon_alive(ble_entry, proc_root=str(self.proc_root)))
        self.assertTrue(self.sup.is_daemon_alive(kiosk_entry, proc_root=str(self.proc_root)))

        # Verify deck_cycle.py cmdline needle matches what supervisor launches
        raw = (self.proc_root / "200" / "cmdline").read_bytes()
        cycle_decoded = raw.replace(b"\x00", b" ").decode("utf-8", "ignore")
        self.assertEqual(cycle_decoded, "/usr/bin/python3 -u /root/deck/lte/lte_watch.py ")

    def test_supervise_once_relaunches_trusted_refuses_untrusted_and_handles_kiosk(self):
        deck = self.root / "deck"
        deck.mkdir(mode=0o700)
        os.chmod(deck, 0o700)
        log_dir = deck / "logs"
        log_file = log_dir / "deck.log"

        # Create one trusted script, one world-writable script, and one already-alive script
        good = deck / "modem_log.py"
        good.write_text("# ok\n", encoding="utf-8")
        os.chmod(good, 0o700)

        bad = deck / "gnss_log.py"
        bad.write_text("# tampered\n", encoding="utf-8")
        os.chmod(bad, 0o777)

        alive_script = deck / "deck_server.py"
        alive_script.write_text("# running\n", encoding="utf-8")
        os.chmod(alive_script, 0o700)
        make_fake_proc_entry(self.proc_root, 300, ["/usr/bin/python3", "-u", str(alive_script)])

        # Legacy ble_poll present, migrated ble_poll missing
        legacy_ble = self.root / "legacy_ble_poll.sh"
        legacy_ble.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(legacy_ble, 0o700)

        # Fake executable am binary that simulates a timeout/failure (must not crash loop)
        fake_am = self.root / "am"
        fake_am.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(fake_am, 0o700)

        spawned = []
        next_pid = [1000]

        def fake_popen(cmd, **kwargs):
            spawned.append((cmd, kwargs))
            next_pid[0] += 1
            return FakeProc(next_pid[0])

        am_calls = []

        def fake_run(cmd, **kwargs):
            am_calls.append((cmd, kwargs))
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=5)

        mini_registry = (
            {"name": "deck_server", "kind": "python", "rel_path": "deck_server.py", "optional": False},
            {"name": "modem_log", "kind": "python", "rel_path": "modem_log.py", "optional": False},
            {"name": "gnss_log", "kind": "python", "rel_path": "gnss_log.py", "optional": False},
            {"name": "ble_poll", "kind": "shell", "rel_path": "ble_poll.sh", "optional": True},
            {
                "name": "deckkiosk",
                "kind": "kiosk",
                "package": "com.local.deckkiosk",
                "activity": "com.local.deckkiosk/.MainActivity",
                "optional": True,
            },
        )

        self.sup.supervise_once(
            registry=mini_registry,
            deck_dir=str(deck),
            log_dir=str(log_dir),
            log_path=str(log_file),
            legacy_ble=str(legacy_ble),
            expected_uid=self.uid,
            proc_root=str(self.proc_root),
            am_bin=str(fake_am),
            popen_fn=fake_popen,
            run_fn=fake_run,
        )

        # Only modem_log.py should have been spawned
        self.assertEqual(len(spawned), 1)
        self.assertEqual(spawned[0][0], ["/usr/bin/python3", "-u", str(good)])
        self.assertTrue(spawned[0][1]["start_new_session"])

        # Kiosk am start was attempted with timeout and failure did not abort the pass
        self.assertEqual(len(am_calls), 1)
        self.assertEqual(am_calls[0][0], [str(fake_am), "start", "-n", "com.local.deckkiosk/.MainActivity"])
        self.assertEqual(am_calls[0][1]["timeout"], 5)

        log_text = log_file.read_text(encoding="utf-8")
        self.assertIn(f"[SUP] relaunched {good} pid=", log_text)
        self.assertIn(f"[SUP] REFUSED {bad}:", log_text)
        self.assertIn("migrate to", log_text)
        self.assertIn("[SUP] kiosk relaunch failed for com.local.deckkiosk", log_text)


class TestConsolidatedBootContracts(unittest.TestCase):
    def test_deck_watchdog_retired(self):
        self.assertFalse(WATCHDOG_PATH.exists(), "deck/deck_watchdog.sh should be retired")

    def test_boot_99_supervises_deck_supervisor_only(self):
        text = BOOT_99_PATH.read_text(encoding="utf-8")
        self.assertIn("deck_supervisor.py", text)
        self.assertNotIn("deck_watchdog.sh", text)
        self.assertIn("sshd -p 2222", text)
        self.assertIn("DECK_BOOT_LIB_ONLY", text)
        self.assertNotIn("/data/local/deck.log", text)

    def test_stage2_service_has_no_duplicate_daemons_or_legacy_log(self):
        text = STAGE2_PATH.read_text(encoding="utf-8")
        for forbidden in (
            "lte_watch.py",
            "rf_collector.py",
            "rf_watchdog.py",
            "usb_pull.py",
            "lte_decode.py",
            "deck_supervisor.py",
            "deck_watchdog.sh",
            "/data/local/deck.log",
        ):
            self.assertNotIn(forbidden, text, f"boot/stage2-service.sh must not reference {forbidden}")
        self.assertIn("hq_ftm", text)
        self.assertIn("wifi/sockets", text)
        self.assertIn("launch_keep.sh", text)


if __name__ == "__main__":
    unittest.main()
