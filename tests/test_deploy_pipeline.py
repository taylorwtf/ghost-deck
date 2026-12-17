import io
import json
import os
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEPLOY_SCRIPT = os.path.join(REPO_ROOT, "scripts", "deploy.sh")


def _parse_version(ver_str):
    return tuple(int(p) for p in ver_str.split("."))


class TestDeployPipeline(unittest.TestCase):
    def test_gitignore_covers_runtime_secrets_and_generated_files(self):
        must_ignore = [
            "deck/xai.key",
            "deck/pylibs/pycrate.whl",
            "deck/logs/other.txt",
            "deck/assets/active.json",
            "deck/assets/grok_1700000000.png",
            "deck/modem_log_state.json.tmp",
        ]
        for path in must_ignore:
            proc = subprocess.run(
                ["git", "check-ignore", "--no-index", path],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Expected .gitignore to match {path}, stderr={proc.stderr!r}",
            )

        # Static operator assets must NOT be ignored
        must_not_ignore = [
            "deck/assets/operator_hud.png",
            "deck/assets/operator_rig.png",
            "deck/assets/operator_splash.mp4",
        ]
        for path in must_not_ignore:
            proc = subprocess.run(
                ["git", "check-ignore", "--no-index", path],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(
                proc.returncode,
                0,
                f"Static asset {path} should not be ignored",
            )

    def test_requirements_txt_pins_compatible_versions(self):
        req_path = os.path.join(REPO_ROOT, "requirements.txt")
        self.assertTrue(os.path.isfile(req_path), "requirements.txt missing")

        pinned = {}
        with open(req_path, encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                m = re.match(r"^([A-Za-z0-9_.-]+)==([0-9]+(?:\.[0-9]+)*)$", line)
                self.assertIsNotNone(m, f"Expected exact pin (pkg==ver), got: {line!r}")
                pinned[m.group(1).lower()] = _parse_version(m.group(2))

        expected_mins = {
            "crcmod": (1, 7),
            "pycrate": (0, 7, 0),
            "pyserial": (3, 5),
            "pyusb": (1, 2, 1),
        }
        for pkg, min_ver in expected_mins.items():
            self.assertIn(pkg, pinned, f"{pkg} missing from requirements.txt")
            self.assertGreaterEqual(
                pinned[pkg],
                min_ver,
                f"{pkg}=={pinned[pkg]} is below minimum {min_ver}",
            )

    def test_chroot_packages_manifest_and_docs_references(self):
        pkg_path = os.path.join(REPO_ROOT, "chroot-packages.txt")
        self.assertTrue(os.path.isfile(pkg_path), "chroot-packages.txt missing")

        with open(pkg_path, encoding="utf-8") as fh:
            raw_text = fh.read()

        apt_packages = {
            line.strip()
            for line in raw_text.splitlines()
            if line.strip() and not line.strip().startswith("#")
        }
        required_apt = {
            "python3",
            "openssh-server",
            "procps",
            "util-linux",
            "iproute2",
            "net-tools",
            "coreutils",
        }
        self.assertTrue(
            required_apt.issubset(apt_packages),
            f"Missing apt packages: {required_apt - apt_packages}",
        )

        for android_bin in (
            "/system/bin/dumpsys",
            "/system/bin/am",
            "/system/bin/tinycap",
            "/system/bin/input",
            "/system/bin/wm",
        ):
            self.assertIn(android_bin, raw_text)

        for doc_rel in ("README.md", "docs/reconstruction.md"):
            with open(os.path.join(REPO_ROOT, doc_rel), encoding="utf-8") as fh:
                doc_text = fh.read()
            for ref in (
                "requirements.txt",
                "chroot-packages.txt",
                "deploy-manifest.txt",
                "scripts/deploy.sh",
            ):
                self.assertIn(ref, doc_text, f"{doc_rel} must reference {ref}")

    def test_lte_decode_has_no_runtime_http_fetch_and_fails_cleanly_to_standby(self):
        lte_decode_path = os.path.join(REPO_ROOT, "deck", "lte_decode.py")
        with open(lte_decode_path, encoding="utf-8") as fh:
            src = fh.read()

        self.assertNotIn("127.0.0.1:8099", src)
        self.assertNotIn("urllib", src)
        self.assertNotIn("/root/deck/pylibs", src)
        self.assertNotIn("sys.py", src)

        # Import deck/lte_decode.py and verify ensure_pycrate() fails cleanly to STANDBY
        deck_dir = os.path.join(REPO_ROOT, "deck")
        if deck_dir not in sys.path:
            sys.path.insert(0, deck_dir)
        import lte_decode  # noqa: E402

        orig_import = __import__

        def block_pycrate(name, *args, **kwargs):
            if name in ("pycrate_lte", "pycrate_asn1dir"):
                raise ImportError(f"No module named '{name}'")
            return orig_import(name, *args, **kwargs)

        err_buf = io.StringIO()
        with mock.patch("builtins.__import__", side_effect=block_pycrate):
            with redirect_stderr(err_buf):
                ready = lte_decode.ensure_pycrate()

        self.assertFalse(ready)
        self.assertIn("STANDBY", err_buf.getvalue())

        with tempfile.TemporaryDirectory() as td:
            state_path = os.path.join(td, "lte_state.json")
            with mock.patch.object(lte_decode, "LTE_STATE", state_path):
                lte_decode.write_standby_state("pycrate_missing")
            with open(state_path, encoding="utf-8") as fh:
                state = json.load(fh)
            self.assertEqual(state["state"], "STANDBY")
            self.assertEqual(state["standby_reason"], "pycrate_missing")

    def test_deploy_dry_run_produces_clean_ustar_archive(self):
        with tempfile.TemporaryDirectory() as td:
            archive = os.path.join(td, "deploy.tar")
            proc = subprocess.run(
                ["sh", DEPLOY_SCRIPT, "--dry-run", "--output", archive],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"deploy.sh --dry-run failed:\nstdout={proc.stdout}\nstderr={proc.stderr}",
            )
            self.assertTrue(os.path.isfile(archive), "ustar archive not created")

            # Verify raw POSIX ustar header magic at offset 257 (no GNU pax headers)
            with open(archive, "rb") as fh:
                first_header = fh.read(512)
            self.assertGreaterEqual(len(first_header), 512)
            magic = first_header[257:263]
            self.assertIn(
                magic,
                (b"ustar\x00", b"ustar "),
                f"Expected POSIX ustar magic, got {magic!r}",
            )
            # First entry must not be a PAX global/extended header ('x' or 'g')
            self.assertNotIn(first_header[156:157], (b"x", b"g"))

            # Verify archive contents via tarfile
            with tarfile.open(archive, "r:") as tf:
                self.assertEqual(tf.pax_headers, {}, "Archive must not contain PAX headers")
                members = tf.getmembers()
                names = [m.name.lstrip("./") for m in members]
                for m in members:
                    self.assertEqual(
                        m.pax_headers,
                        {},
                        f"Member {m.name} unexpectedly has PAX headers",
                    )

            # Must include essential runtime files
            for required in (
                "boot/99-deck.sh",
                "boot/stage2-service.sh",
                "deck/deck_server.py",
                "deck/deck_watchdog.sh",
                "deck/rf_collector.py",
                "deck/lte_decode.py",
                "deck/lte/lte_watch.py",
                "deck/lte/qcsuper/qcsuper.py",
                "deck/index.html",
            ):
                self.assertIn(required, names, f"Missing required runtime file: {required}")

            # Must exclude 28 MB external binaries, phase reports, and diagnostic scripts
            for name in names:
                self.assertNotIn(
                    "qcsuper/src/qcsuper/inputs/external",
                    name,
                    f"External binary leaked into archive: {name}",
                )
            for forbidden in (
                "deck/STAGE2_REPORT.md",
                "deck/STAGE2_5_REPORT.md",
                "deck/atdrv.py",
                "deck/atdrv2.py",
                "deck/census.py",
                "deck/db_inspect.py",
                "deck/diag_check.py",
                "deck/direct2.py",
                "deck/ld_test.py",
                "deck/lte_dm.py",
                "deck/lte_restart.py",
                "deck/rfdb.py",
                "deck/rs.sh",
                "deck/soak_sample.py",
            ):
                self.assertNotIn(forbidden, names, f"Excluded file present in archive: {forbidden}")

            # Payload must be dramatically smaller than the 33 MB wholesale copy (>85% reduction)
            archive_size = os.path.getsize(archive)
            self.assertLess(
                archive_size,
                5 * 1024 * 1024,
                f"Expected deploy archive < 5 MB, got {archive_size} bytes",
            )

    def test_deploy_dry_run_with_offline_wheelhouse(self):
        with tempfile.TemporaryDirectory() as td:
            whl_dir = os.path.join(td, "wheelhouse")
            os.makedirs(whl_dir)
            dummy_whl = os.path.join(whl_dir, "pycrate-0.7.11-py2.py3-none-any.whl")
            with open(dummy_whl, "wb") as fh:
                fh.write(b"PK\x05\x06" + b"\x00" * 18)

            archive = os.path.join(td, "deploy-whl.tar")
            proc = subprocess.run(
                [
                    "sh",
                    DEPLOY_SCRIPT,
                    "--dry-run",
                    "--wheelhouse",
                    whl_dir,
                    "--output",
                    archive,
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"deploy.sh --wheelhouse failed:\n{proc.stderr}",
            )
            with tarfile.open(archive, "r:") as tf:
                names = [m.name.lstrip("./") for m in tf.getmembers()]
            self.assertIn("wheelhouse/requirements.txt", names)
            self.assertIn("wheelhouse/pycrate-0.7.11-py2.py3-none-any.whl", names)

    def test_local_apply_enforces_trust_checks_and_preserves_device_state(self):
        with tempfile.TemporaryDirectory() as td:
            fake_ch = os.path.join(td, "linux")
            deck_dir = os.path.join(fake_ch, "root", "deck")
            assets_dir = os.path.join(deck_dir, "assets")
            logs_dir = os.path.join(deck_dir, "logs")
            os.makedirs(assets_dir)
            os.makedirs(logs_dir)

            # Intentionally create unsafe modes before deploy
            os.chmod(deck_dir, 0o777)
            os.chmod(logs_dir, 0o777)

            # Seed existing device-local state files that must NEVER be overwritten
            state_files = {
                os.path.join(deck_dir, "rf.db"): b"SQLite format 3\x00sentinel",
                os.path.join(deck_dir, "ha_token"): b"ha-secret-token\n",
                os.path.join(deck_dir, "deck_token"): b"deck-secret-token\n",
                os.path.join(deck_dir, "xai.key"): b"xai-secret-key\n",
                os.path.join(assets_dir, "active.json"): b'{"portrait":"grok_1.png"}',
            }
            for path, content in state_files.items():
                with open(path, "wb") as fh:
                    fh.write(content)
                os.chmod(path, 0o600)

            archive = os.path.join(td, "deploy.tar")
            proc = subprocess.run(
                [
                    "sh",
                    DEPLOY_SCRIPT,
                    "--local-apply",
                    fake_ch,
                    "--output",
                    archive,
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"deploy.sh --local-apply failed:\nstdout={proc.stdout}\nstderr={proc.stderr}",
            )

            # Verify existing device-local state files are untouched
            for path, expected in state_files.items():
                self.assertTrue(os.path.isfile(path), f"State file deleted: {path}")
                with open(path, "rb") as fh:
                    self.assertEqual(fh.read(), expected, f"State file modified: {path}")

            # Verify modes have no 0022 write bits and logs is 0700
            self.assertEqual(stat.S_IMODE(os.stat(deck_dir).st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(os.stat(logs_dir).st_mode), 0o700)
            self.assertEqual(
                stat.S_IMODE(os.stat(os.path.join(deck_dir, "deck_watchdog.sh")).st_mode),
                0o755,
            )
            self.assertEqual(
                stat.S_IMODE(os.stat(os.path.join(deck_dir, "index.html")).st_mode),
                0o644,
            )

            # Verify boot/99-deck.sh and deck/deck_watchdog.sh trust checks pass
            uid = os.getuid()
            verify_cmd = f"""
set -eu
DECK_BOOT_LIB_ONLY=1 . "{fake_ch}/boot/99-deck.sh"
verify_chroot_paths "{fake_ch}" "{uid}"
verify_trusted_dir "{deck_dir}/logs" "{uid}"
verify_trusted_script "{deck_dir}/deck_watchdog.sh" "{uid}"

DECK_WATCHDOG_LIB_ONLY=1 . "{deck_dir}/deck_watchdog.sh"
for s in deck_server.py rf_collector.py lte_decode.py usb_pull.py talk_ptt.py; do
  verify_trusted_script "{deck_dir}/$s" "{uid}"
done
verify_trusted_script "{deck_dir}/lte/lte_watch.py" "{uid}"
"""
            trust_proc = subprocess.run(
                ["sh", "-c", verify_cmd],
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                trust_proc.returncode,
                0,
                f"Trust checks failed after deploy:\nstderr={trust_proc.stderr}",
            )

            # Also verify device deployment script enforces uid 0 ownership and offline pip install
            with open(DEPLOY_SCRIPT, encoding="utf-8") as fh:
                deploy_src = fh.read()
            self.assertIn("chown -R 0:0", deploy_src)
            self.assertIn("--no-index --find-links=", deploy_src)
            self.assertIn("/data/local/tmp/", deploy_src)


if __name__ == "__main__":
    unittest.main()
