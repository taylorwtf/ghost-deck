#!/usr/bin/env python3
"""Unit tests for deck/deck_supervisor.py: reaping, backoff, and log rotation."""

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_supervisor as sup_mod


def _zombie_children_of(parent_pid):
    """Return list of zombie child PIDs currently owned by parent_pid."""
    zombies = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open("/proc/%s/status" % entry, "r") as fh:
                state = ""
                ppid = -1
                for line in fh:
                    if line.startswith("State:"):
                        state = line.split(":", 1)[1].strip()
                    elif line.startswith("PPid:"):
                        ppid = int(line.split(":", 1)[1].strip())
                if ppid == parent_pid and state.startswith("Z"):
                    zombies.append(int(entry))
        except OSError:
            continue
    return zombies


def _wait_until_exited(proc, timeout=5.0):
    """Wait until proc enters zombie/exited state without reaping it."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with open("/proc/%d/status" % proc.pid, "r") as fh:
                for line in fh:
                    if line.startswith("State:") and "Z" in line:
                        return True
        except FileNotFoundError:
            return True
        time.sleep(0.02)
    return False


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = float(start)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class TestDeckSupervisor(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="deck_sup_test_")
        self.log_path = os.path.join(self.tmpdir, "deck.log")
        self.spawned_procs = []

    def tearDown(self):
        for p in self.spawned_procs:
            if p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=2)
                except Exception:
                    try:
                        p.kill()
                        p.wait(timeout=2)
                    except Exception:
                        pass
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_script(self, name, body):
        path = os.path.join(self.tmpdir, name)
        with open(path, "w") as fh:
            fh.write(body)
        os.chmod(path, 0o700)
        return path

    def test_reaps_zombies_across_three_crash_cycles(self):
        """Reproduces 3 crash cycles like zombie_repro.log; zero Z children remain."""
        crash_script = self._write_script(
            "crash_daemon.py",
            "import sys\nprint('crashing', flush=True)\nsys.exit(1)\n",
        )
        clock = FakeClock(1000.0)
        sup = sup_mod.Supervisor(
            daemons=[crash_script],
            log_path=self.log_path,
            python_bin=sys.executable,
            clock=clock,
        )

        # Cycle 1, 2, 3: launch -> wait for crash -> reap on tick -> advance past backoff
        expected_delays = [20, 40, 80]
        for cycle, delay in enumerate(expected_delays, start=1):
            launched = sup.step()
            self.assertEqual(len(launched), 1, "cycle %d should launch daemon" % cycle)
            proc = sup.procs[crash_script]
            self.spawned_procs.append(proc)

            self.assertTrue(
                _wait_until_exited(proc),
                "cycle %d child should exit promptly" % cycle,
            )

            # Next tick detects exit, reaps child, and schedules backoff
            clock.advance(20)
            launched_after_crash = sup.step()
            self.assertEqual(launched_after_crash, [])
            self.assertEqual(
                _zombie_children_of(os.getpid()),
                [],
                "zero zombie children may remain after cycle %d tick" % cycle,
            )
            self.assertNotIn(crash_script, sup.procs)

            # Advance just enough to reach next_retry_at for the next cycle
            clock.advance(delay)

    def test_reaps_sigterm_stopped_healthy_daemon_and_relaunches_immediately(self):
        """Simulates deck_cycle.py SIGTERM on a healthy daemon (>120s uptime)."""
        long_script = self._write_script(
            "healthy_daemon.py",
            "import signal, sys, time\n"
            "signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))\n"
            "time.sleep(60)\n",
        )
        clock = FakeClock(2000.0)
        sup = sup_mod.Supervisor(
            daemons=[long_script],
            log_path=self.log_path,
            python_bin=sys.executable,
            clock=clock,
        )

        # Initial launch at t=2000
        launched = sup.step()
        self.assertEqual(len(launched), 1)
        first_proc = sup.procs[long_script]
        self.spawned_procs.append(first_proc)

        # Daemon runs past the 120-second stability window
        clock.advance(130)
        self.assertEqual(sup.step(), [])
        self.assertEqual(sup.state[long_script]["failures"], 0)

        # Operator sends SIGTERM (deck_cycle.py)
        os.kill(first_proc.pid, signal.SIGTERM)
        self.assertTrue(_wait_until_exited(first_proc))

        # Next tick reaps the stopped child and relaunches immediately (no backoff)
        clock.advance(20)
        relaunched = sup.step()
        self.assertEqual(len(relaunched), 1)
        second_proc = sup.procs[long_script]
        self.spawned_procs.append(second_proc)
        self.assertNotEqual(first_proc.pid, second_proc.pid)
        self.assertEqual(sup.state[long_script]["failures"], 0)
        self.assertEqual(_zombie_children_of(os.getpid()), [])

    def test_exponential_backoff_doubles_to_cap_and_resets_after_stability(self):
        """Backoff doubles 20 -> 40 -> 80 -> 160 -> 300 -> 300 and resets after 120s."""
        crash_script = self._write_script(
            "flaky_daemon.py",
            "import sys\nsys.exit(1)\n",
        )
        clock = FakeClock(5000.0)
        sup = sup_mod.Supervisor(
            daemons=[crash_script],
            log_path=self.log_path,
            python_bin=sys.executable,
            clock=clock,
        )

        expected_delays = [20, 40, 80, 160, 300, 300]
        for idx, expected_delay in enumerate(expected_delays, start=1):
            launched = sup.step()
            self.assertEqual(len(launched), 1, "attempt %d should launch" % idx)
            proc = sup.procs[crash_script]
            self.spawned_procs.append(proc)
            self.assertTrue(_wait_until_exited(proc))

            # Tick 20s later: rapid exit recorded, backoff scheduled
            clock.advance(20)
            self.assertEqual(sup.step(), [])
            st = sup.state[crash_script]
            self.assertEqual(st["failures"], idx)
            self.assertEqual(st["next_retry_at"], clock.now + expected_delay)

            # Still throttled 1 second before retry deadline
            clock.advance(expected_delay - 1)
            self.assertEqual(sup.step(), [], "should still be throttled on attempt %d" % idx)

            # Allowed at retry deadline
            clock.advance(1)

        # Now replace script with a healthy long-running daemon
        with open(crash_script, "w") as fh:
            fh.write(
                "import signal, sys, time\n"
                "signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))\n"
                "time.sleep(60)\n"
            )
        launched = sup.step()
        self.assertEqual(len(launched), 1)
        healthy_proc = sup.procs[crash_script]
        self.spawned_procs.append(healthy_proc)

        # Still below 120s stability window -> failures not yet reset
        clock.advance(100)
        self.assertEqual(sup.step(), [])
        self.assertEqual(sup.state[crash_script]["failures"], len(expected_delays))

        # Past 120s stability window -> backoff counter resets to 0
        clock.advance(25)
        self.assertEqual(sup.step(), [])
        self.assertEqual(sup.state[crash_script]["failures"], 0)
        self.assertEqual(sup.state[crash_script]["next_retry_at"], 0.0)

    def test_copy_truncate_rotation_preserves_fd_and_bounds_total_bytes(self):
        """Copy-truncate keeps inode/FD intact, max .1/.2 archives, under total cap."""
        max_bytes = 256
        total_cap = max_bytes * 3  # active + .1 + .2

        with open(self.log_path, "a") as daemon_fd:
            orig_ino = os.stat(self.log_path).st_ino

            for i in range(8):
                # Write a chunk that reaches the threshold (8 + (max_bytes - 9) + 1 == max_bytes)
                chunk = ("line-%02d-" % i) + ("x" * (max_bytes - 9)) + "\n"
                daemon_fd.write(chunk)
                daemon_fd.flush()

                rotated = sup_mod.rotate_log(self.log_path, max_bytes=max_bytes, backups=2)
                self.assertTrue(rotated, "rotation %d should occur" % i)

                # Inode preserved and active log truncated to 0
                self.assertEqual(os.stat(self.log_path).st_ino, orig_ino)
                self.assertEqual(os.path.getsize(self.log_path), 0)

                # Never creates .3
                self.assertFalse(os.path.exists(self.log_path + ".3"))

                # Total bytes across active + .1 + .2 stays bounded under total_cap
                total = 0
                for suffix in ("", ".1", ".2"):
                    p = self.log_path + suffix
                    if os.path.exists(p):
                        total += os.path.getsize(p)
                self.assertLessEqual(total, total_cap)

            # Subsequent write on the existing open FD lands at offset 0 of active log
            daemon_fd.write("after-rotate\n")
            daemon_fd.flush()

        with open(self.log_path, "r") as fh:
            self.assertEqual(fh.read(), "after-rotate\n")

    def test_rotate_log_refuses_symlinks(self):
        """rotate_log refuses symlinked logs and symlinked archive targets."""
        target = os.path.join(self.tmpdir, "real.log")
        with open(target, "wb") as fh:
            fh.write(b"a" * 512)

        sym_log = os.path.join(self.tmpdir, "sym.log")
        os.symlink(target, sym_log)
        self.assertFalse(sup_mod.rotate_log(sym_log, max_bytes=128, backups=2))
        self.assertEqual(os.path.getsize(target), 512)

        # Symlinked .1 archive target
        os.symlink(target, self.log_path + ".1")
        with open(self.log_path, "wb") as fh:
            fh.write(b"b" * 512)
        self.assertFalse(sup_mod.rotate_log(self.log_path, max_bytes=128, backups=2))
        self.assertEqual(os.path.getsize(self.log_path), 512)

    def test_sntp_exit_status_not_broken_by_sigchld(self):
        """SIGCHLD must not be SIG_IGN so subprocess.call exit statuses still work."""
        self.assertNotEqual(signal.getsignal(signal.SIGCHLD), signal.SIG_IGN)
        rc = subprocess.call([sys.executable, "-c", "import sys; sys.exit(7)"])
        self.assertEqual(rc, 7)


if __name__ == "__main__":
    unittest.main()
