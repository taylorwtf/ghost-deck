#!/usr/bin/env python3
"""Regression tests for Ghost Deck payload architecture hygiene and qcsuper --tcp support."""

import importlib
import os
import socket
import struct
import sys
import tempfile
import types
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
QCSUPER_SRC_DIR = os.path.join(DECK_DIR, "lte", "qcsuper", "src")
EXTERNAL_ADB_DIR = os.path.join(QCSUPER_SRC_DIR, "qcsuper", "inputs", "external", "adb")
ADB_BRIDGE_BIN = os.path.join(QCSUPER_SRC_DIR, "qcsuper", "inputs", "adb_bridge", "adb_bridge")

EM_386 = 3
EM_ARM = 40
EM_X86_64 = 62
EM_AARCH64 = 183

ELF_MACHINE_NAMES = {
    EM_386: "x86",
    EM_ARM: "arm32",
    EM_X86_64: "x86-64",
    EM_AARCH64: "arm64",
}

MACHO_SINGLE_MAGICS = {
    b"\xfe\xed\xfa\xce",  # MH_MAGIC (32-bit BE)
    b"\xce\xfa\xed\xfe",  # MH_CIGAM (32-bit LE)
    b"\xfe\xed\xfa\xcf",  # MH_MAGIC_64 (64-bit BE)
    b"\xcf\xfa\xed\xfe",  # MH_CIGAM_64 (64-bit LE)
    b"\xca\xfe\xba\xbf",  # FAT_MAGIC_64 (BE)
    b"\xbf\xba\xfe\xca",  # FAT_CIGAM_64 (LE)
}


def classify_disallowed_binary(path):
    """Return a reason string if *path* is a non-arm64 ELF, Mach-O, or PE binary, else None."""
    try:
        with open(path, "rb") as fh:
            header = fh.read(64)
            if len(header) < 4:
                return None

            magic4 = header[:4]

            # ELF binary: permit only arm64 (EM_AARCH64).
            if magic4 == b"\x7fELF" and len(header) >= 20:
                ei_data = header[5]
                endian = "<" if ei_data == 1 else ">" if ei_data == 2 else None
                if endian is None:
                    return "disallowed ELF binary (unknown endianness)"
                (e_machine,) = struct.unpack_from(endian + "H", header, 18)
                if e_machine == EM_AARCH64:
                    return None
                arch = ELF_MACHINE_NAMES.get(e_machine, f"e_machine={e_machine}")
                return f"disallowed ELF binary ({arch})"

            # Mach-O 32-bit, 64-bit, or 64-bit fat binary.
            if magic4 in MACHO_SINGLE_MAGICS:
                return "disallowed Mach-O binary"

            # Mach-O 32-bit universal/fat binary (distinguished from Java class files).
            if magic4 in (b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca") and len(header) >= 8:
                endian = ">" if magic4 == b"\xca\xfe\xba\xbe" else "<"
                (nfat_arch,) = struct.unpack_from(endian + "I", header, 4)
                if 1 <= nfat_arch <= 20:
                    return "disallowed Mach-O universal binary"

            # PE / Windows executable or DLL (MZ header + PE\0\0 signature at e_lfanew).
            if header[:2] == b"MZ" and len(header) >= 64:
                (pe_offset,) = struct.unpack_from("<I", header, 0x3C)
                if pe_offset >= 64:
                    fh.seek(pe_offset)
                    if fh.read(4) == b"PE\x00\x00":
                        return "disallowed PE/Windows binary"
    except OSError:
        return None

    return None


class _StubModule(types.ModuleType):
    """Minimal stand-in for optional third-party runtime packages when absent in test envs."""

    def __getattr__(self, name):
        if name == "mkCrcFun":
            return lambda *args, **kwargs: (lambda data: 0)
        return type(name, (Exception,), {}) if name.endswith("Error") else mock.MagicMock()


def _missing_qcsuper_dependency_stubs():
    stubs = {}
    for mod_name in ("serial", "usb", "usb.core", "usb.util", "crcmod"):
        if mod_name in sys.modules:
            continue
        try:
            importlib.import_module(mod_name)
        except ImportError:
            stubs[mod_name] = _StubModule(mod_name)
    if "usb" in stubs and "usb.core" in stubs:
        stubs["usb"].core = stubs["usb.core"]
    if "usb" in stubs and "usb.util" in stubs:
        stubs["usb"].util = stubs["usb.util"]
    return stubs


class TestDeckPayload(unittest.TestCase):
    def test_no_disallowed_binaries_in_deck(self):
        self.assertFalse(
            os.path.exists(EXTERNAL_ADB_DIR),
            f"Vendored host ADB directory should be removed: {EXTERNAL_ADB_DIR}",
        )

        offenders = []
        for root, _, filenames in os.walk(DECK_DIR):
            for name in sorted(filenames):
                full_path = os.path.join(root, name)
                if os.path.islink(full_path):
                    continue
                reason = classify_disallowed_binary(full_path)
                if reason is not None:
                    rel_path = os.path.relpath(full_path, REPO_ROOT)
                    offenders.append(f"{rel_path}: {reason}")

        self.assertEqual(
            offenders,
            [],
            "Found disallowed non-arm64 binaries under deck/:\n" + "\n".join(offenders),
        )

    def test_arm64_adb_bridge_is_permitted(self):
        self.assertTrue(
            os.path.isfile(ADB_BRIDGE_BIN),
            f"Expected arm64 adb_bridge binary at {ADB_BRIDGE_BIN}",
        )
        self.assertIsNone(classify_disallowed_binary(ADB_BRIDGE_BIN))

    def test_binary_classifier_handles_architectures_and_formats(self):
        with tempfile.TemporaryDirectory(prefix="ghost_deck_payload_test_") as tmpdir:
            def _write(name, payload):
                path = os.path.join(tmpdir, name)
                with open(path, "wb") as fh:
                    fh.write(payload)
                return path

            def _elf(machine):
                header = bytearray(64)
                header[0:4] = b"\x7fELF"
                header[4] = 2  # 64-bit
                header[5] = 1  # little-endian
                struct.pack_into("<H", header, 18, machine)
                return bytes(header)

            pe_header = bytearray(128)
            pe_header[0:2] = b"MZ"
            struct.pack_into("<I", pe_header, 0x3C, 0x80 - 4)
            pe_header[0x80 - 4 : 0x80] = b"PE\x00\x00"

            macho_64 = b"\xcf\xfa\xed\xfe" + b"\x00" * 60
            macho_fat = b"\xca\xfe\xba\xbe" + struct.pack(">I", 2) + b"\x00" * 56
            mz_text = b"MZ this is just a plain text file, not a PE binary\n" + b"x" * 64

            self.assertIsNone(classify_disallowed_binary(_write("ok_arm64.elf", _elf(EM_AARCH64))))
            self.assertIn("x86-64", classify_disallowed_binary(_write("bad_x86_64.elf", _elf(EM_X86_64))))
            self.assertIn("x86", classify_disallowed_binary(_write("bad_x86.elf", _elf(EM_386))))
            self.assertIn("Mach-O", classify_disallowed_binary(_write("bad_macho", macho_64)))
            self.assertIn("Mach-O", classify_disallowed_binary(_write("bad_fat", macho_fat)))
            self.assertIn("PE/Windows", classify_disallowed_binary(_write("bad.exe", bytes(pe_header))))
            self.assertIsNone(classify_disallowed_binary(_write("mz.txt", mz_text)))

    def test_qcsuper_main_and_tcp_connector_work_without_external_adb(self):
        self.assertFalse(os.path.exists(EXTERNAL_ADB_DIR))

        stubs = _missing_qcsuper_dependency_stubs()
        saved_qcsuper = {
            name: mod
            for name, mod in list(sys.modules.items())
            if name == "qcsuper" or name.startswith("qcsuper.")
        }
        for name in saved_qcsuper:
            sys.modules.pop(name, None)

        added_path = QCSUPER_SRC_DIR not in sys.path
        if added_path:
            sys.path.insert(0, QCSUPER_SRC_DIR)

        try:
            with mock.patch.dict(sys.modules, stubs):
                qcsuper_main = importlib.import_module("qcsuper.main")
                tcp_mod = importlib.import_module("qcsuper.inputs.tcp_connector")
                TcpConnector = tcp_mod.TcpConnector

                # Verify main() accepts --tcp 127.0.0.1:9999 and invokes TcpConnector.
                fake_input = mock.MagicMock()
                fake_input.modules = []
                fake_input.add_module.side_effect = fake_input.modules.append

                with (
                    mock.patch.object(qcsuper_main, "TcpConnector", return_value=fake_input) as tcp_ctor,
                    mock.patch.object(
                        sys,
                        "argv",
                        ["qcsuper.py", "--tcp", "127.0.0.1:9999", "--info"],
                    ),
                ):
                    rc = qcsuper_main.main()

                self.assertEqual(rc, 0)
                tcp_ctor.assert_called_once_with("127.0.0.1:9999")
                fake_input.run.assert_called_once_with()
                fake_input.dispose.assert_called_once_with()

                # Verify TcpConnector connects cleanly to a local loopback listener.
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                    listener.bind(("127.0.0.1", 0))
                    listener.listen(1)
                    port = listener.getsockname()[1]

                    connector = TcpConnector(f"127.0.0.1:{port}")
                    try:
                        conn, _ = listener.accept()
                        conn.close()
                        self.assertFalse(connector.received_first_packet)
                    finally:
                        connector.socket.close()
        finally:
            for name in list(sys.modules):
                if name == "qcsuper" or name.startswith("qcsuper."):
                    sys.modules.pop(name, None)
            sys.modules.update(saved_qcsuper)
            if added_path and QCSUPER_SRC_DIR in sys.path:
                sys.path.remove(QCSUPER_SRC_DIR)


if __name__ == "__main__":
    unittest.main()
