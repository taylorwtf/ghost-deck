"""Passive-only BLE scanner backends and Bluetooth state restoration guard.

Non-goals strictly enforced:
- No active scanning (``LE_Scan_Type = 0x00`` passive only).
- No GATT connections, pairing, or BLE transmission / spoofing.
- ZERO-MOCK: never yields synthetic frames.
"""

from __future__ import annotations

import errno
import os
import select
import shutil
import socket
import struct
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional, Sequence

from . import (
    BACKEND_ANDROID_CLI,
    BACKEND_LINUX_HCI,
    BACKEND_USB_OTG,
    BACKEND_WCNSS_SMD,
)
from .ad_parser import (
    BtmonTextParser,
    HCI_EVENT_PKT,
    HCI_EVT_LE_META,
    parse_dumpsys_bluetooth_state,
    parse_hci_le_adv_packet,
)
from .discovery import AF_BLUETOOTH_NUM, BTPROTO_HCI_NUM

HCI_COMMAND_PKT = 0x01
SOL_HCI = 0
HCI_FILTER = 2

# LE Controller Commands (OGF = 0x08)
OPCODE_LE_SET_SCAN_PARAMS = (0x08 << 10) | 0x000B  # 0x200B
OPCODE_LE_SET_SCAN_ENABLE = (0x08 << 10) | 0x000C  # 0x200C

LE_SCAN_TYPE_PASSIVE = 0x00  # Strictly passive: never send SCAN_REQ


class BackendDisconnectedError(RuntimeError):
    """Raised when the underlying BLE adapter or stream disconnects (e.g. USB unplug)."""


class BackendPermissionError(PermissionError):
    """Raised when the underlying BLE backend denies required permissions."""


def build_le_set_passive_scan_params_cmd(
    interval_slots: int = 0x0060,
    window_slots: int = 0x0030,
) -> bytes:
    """Build HCI_LE_Set_Scan_Parameters command strictly in PASSIVE mode (0x00).

    Default interval 0x0060 (60 ms) and window 0x0030 (30 ms) keep a 50% duty cycle
    to minimize 2.4 GHz contention with ``wlan0`` on the shared WCN3680B combo chip.
    """
    params = struct.pack(
        "<BHHBB",
        LE_SCAN_TYPE_PASSIVE,
        interval_slots,
        window_slots,
        0x00,  # Own_Address_Type: Public
        0x00,  # Scanning_Filter_Policy: Accept all advertisements
    )
    return struct.pack("<BHB", HCI_COMMAND_PKT, OPCODE_LE_SET_SCAN_PARAMS, len(params)) + params


def build_le_set_scan_enable_cmd(enable: bool, filter_duplicates: bool = False) -> bytes:
    """Build HCI_LE_Set_Scan_Enable command."""
    params = struct.pack("<BB", 1 if enable else 0, 1 if filter_duplicates else 0)
    return struct.pack("<BHB", HCI_COMMAND_PKT, OPCODE_LE_SET_SCAN_ENABLE, len(params)) + params


def build_le_meta_hci_filter() -> bytes:
    """Build Linux ``struct hci_filter`` (16 bytes) matching HCI LE Meta Event (0x3E)."""
    type_mask = 1 << HCI_EVENT_PKT
    event_mask_lo = 0
    # Event code 0x3E = 62 -> bit (62 - 32) = 30 in event_mask[1]
    event_mask_hi = 1 << (HCI_EVT_LE_META - 32)
    opcode = 0
    return struct.pack("<IIIHH", type_mask, event_mask_lo, event_mask_hi, opcode, 0)


class BluetoothStateGuard:
    """Records prior Bluetooth state and restores it on normal exit, error, or signal."""

    def __init__(
        self,
        *,
        prior_enabled: Optional[bool] = None,
        cmd_bin: Optional[str] = None,
        run_cmd: Optional[Callable[[Sequence[str], float], Any]] = None,
    ) -> None:
        self.prior_enabled = prior_enabled
        self.cmd_bin = cmd_bin
        self.run_cmd = run_cmd
        self.state_modified = False
        self.restored = False
        self.restore_detail = "no_change_needed"
        self._callbacks: List[Callable[[], None]] = []

    def register_cleanup(self, fn: Callable[[], None]) -> None:
        self._callbacks.append(fn)

    def mark_modified(self) -> None:
        self.state_modified = True

    def restore(self) -> Dict[str, Any]:
        """Run all registered cleanup hooks and restore prior BT power state if modified."""
        if self.restored:
            return {"restored": True, "detail": self.restore_detail}

        errors: List[str] = []
        for fn in reversed(self._callbacks):
            try:
                fn()
            except Exception as exc:
                errors.append(str(exc))

        if self.state_modified and self.prior_enabled is not None and self.cmd_bin and self.run_cmd:
            action = "enable" if self.prior_enabled else "disable"
            try:
                self.run_cmd([self.cmd_bin, "bluetooth_manager", action], 2.0)
                self.restore_detail = f"restored_bt_{action}"
            except Exception as exc:
                errors.append(f"bt_restore_failed:{exc}")
                self.restore_detail = "restore_error"
        elif errors:
            self.restore_detail = f"cleanup_errors:{';'.join(errors)}"
        else:
            self.restore_detail = "clean_restore"

        self.restored = True
        return {"restored": True, "detail": self.restore_detail, "errors": errors}

    def __enter__(self) -> "BluetoothStateGuard":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.restore()


class PassiveBleScanner:
    """Abstract interface for passive-only BLE advertisement scanners."""

    backend_name: str = "unknown"

    def start(self) -> None:
        raise NotImplementedError

    def poll(self, timeout: float = 0.5) -> List[Dict[str, Any]]:
        raise NotImplementedError

    def stop(self) -> None:
        raise NotImplementedError


class LinuxHciPassiveScanner(PassiveBleScanner):
    """Raw ``AF_BLUETOOTH`` / ``BTPROTO_HCI`` passive LE advertisement scanner."""

    def __init__(
        self,
        *,
        dev_id: int = 0,
        backend_name: str = BACKEND_LINUX_HCI,
        socket_factory: Callable[..., Any] = socket.socket,
    ) -> None:
        self.dev_id = int(dev_id)
        self.backend_name = backend_name
        self.socket_factory = socket_factory
        self._sock: Optional[Any] = None
        self._scan_enabled = False

    def start(self) -> None:
        try:
            sock = self.socket_factory(AF_BLUETOOTH_NUM, socket.SOCK_RAW, BTPROTO_HCI_NUM)
        except PermissionError as exc:
            raise BackendPermissionError("raw_hci_permission_denied") from exc
        except OSError as exc:
            if exc.errno in (errno.EPERM, errno.EACCES):
                raise BackendPermissionError("raw_hci_permission_denied") from exc
            raise BackendDisconnectedError(f"raw_hci_open_failed:{exc.errno}") from exc

        try:
            sock.bind((self.dev_id,))
            sock.setsockopt(SOL_HCI, HCI_FILTER, build_le_meta_hci_filter())
            sock.setblocking(False)
            sock.send(build_le_set_passive_scan_params_cmd())
            sock.send(build_le_set_scan_enable_cmd(True, filter_duplicates=False))
            self._sock = sock
            self._scan_enabled = True
        except PermissionError as exc:
            try:
                sock.close()
            except OSError:
                pass
            raise BackendPermissionError("raw_hci_bind_or_scan_denied") from exc
        except OSError as exc:
            try:
                sock.close()
            except OSError:
                pass
            if exc.errno in (errno.EPERM, errno.EACCES):
                raise BackendPermissionError("raw_hci_bind_or_scan_denied") from exc
            raise BackendDisconnectedError(f"raw_hci_start_failed:{exc.errno}") from exc

    def poll(self, timeout: float = 0.5) -> List[Dict[str, Any]]:
        if self._sock is None:
            raise BackendDisconnectedError("hci_socket_closed")
        try:
            ready, _, _ = select.select([self._sock], [], [], timeout)
        except (OSError, ValueError) as exc:
            raise BackendDisconnectedError(f"hci_select_failed:{exc}") from exc
        if not ready:
            return []

        try:
            pkt = self._sock.recv(1024)
        except BlockingIOError:
            return []
        except OSError as exc:
            if exc.errno in (errno.ENODEV, errno.ENETDOWN, errno.EIO, errno.EBADF, errno.EPIPE):
                raise BackendDisconnectedError(f"hci_disconnected:errno_{exc.errno}") from exc
            raise BackendDisconnectedError(f"hci_recv_failed:errno_{exc.errno}") from exc

        if not pkt:
            raise BackendDisconnectedError("hci_eof")

        return parse_hci_le_adv_packet(pkt, backend=self.backend_name)

    def stop(self) -> None:
        sock = self._sock
        self._sock = None
        if sock is None:
            return
        if self._scan_enabled:
            self._scan_enabled = False
            try:
                sock.send(build_le_set_scan_enable_cmd(False, filter_duplicates=False))
            except OSError:
                pass
        try:
            sock.close()
        except OSError:
            pass


class BtmonPassiveScanner(PassiveBleScanner):
    """Read-only passive ``btmon`` stream scanner (fallback when raw socket bind is absent)."""

    def __init__(
        self,
        *,
        btmon_bin: Optional[str] = None,
        interface: Optional[str] = None,
        backend_name: str = BACKEND_LINUX_HCI,
    ) -> None:
        self.btmon_bin = btmon_bin or shutil.which("btmon")
        self.interface = interface
        self.backend_name = backend_name
        self._proc: Optional[subprocess.Popen[str]] = None
        self._parser = BtmonTextParser(backend=backend_name)

    def start(self) -> None:
        if not self.btmon_bin:
            raise BackendDisconnectedError("btmon_binary_missing")
        argv = [self.btmon_bin, "--color", "never"]
        if self.interface:
            argv.extend(["-i", self.interface])
        try:
            self._proc = subprocess.Popen(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
        except PermissionError as exc:
            raise BackendPermissionError("btmon_permission_denied") from exc
        except OSError as exc:
            raise BackendDisconnectedError(f"btmon_launch_failed:{exc}") from exc

    def poll(self, timeout: float = 0.5) -> List[Dict[str, Any]]:
        if self._proc is None or self._proc.stdout is None:
            raise BackendDisconnectedError("btmon_not_running")
        if self._proc.poll() is not None:
            raise BackendDisconnectedError(f"btmon_exited:{self._proc.returncode}")

        ready, _, _ = select.select([self._proc.stdout], [], [], timeout)
        if not ready:
            return []

        line = self._proc.stdout.readline()
        if not line:
            rec = self._parser.flush()
            if rec is not None:
                return [rec]
            raise BackendDisconnectedError("btmon_eof")

        rec = self._parser.feed_line(line)
        return [rec] if rec is not None else []

    def stop(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except OSError:
                pass
        except OSError:
            pass


class WcnssSmdPassiveScanner(PassiveBleScanner):
    """Read-only passive H4 event packet reader on an uncontested ``/dev/smd2`` or ``/dev/smd3``."""

    backend_name = BACKEND_WCNSS_SMD

    def __init__(self, device_path: str = "/dev/smd3") -> None:
        self.device_path = device_path
        self._fd: Optional[int] = None
        self._buf = bytearray()

    def start(self) -> None:
        try:
            self._fd = os.open(self.device_path, os.O_RDONLY | os.O_NONBLOCK)
        except PermissionError as exc:
            raise BackendPermissionError(f"smd_permission_denied:{self.device_path}") from exc
        except OSError as exc:
            if exc.errno in (errno.EPERM, errno.EACCES):
                raise BackendPermissionError(f"smd_permission_denied:{self.device_path}") from exc
            raise BackendDisconnectedError(f"smd_open_failed:{exc.errno}") from exc

    def poll(self, timeout: float = 0.5) -> List[Dict[str, Any]]:
        if self._fd is None:
            raise BackendDisconnectedError("smd_closed")
        ready, _, _ = select.select([self._fd], [], [], timeout)
        if not ready:
            return []
        try:
            chunk = os.read(self._fd, 1024)
        except BlockingIOError:
            return []
        except OSError as exc:
            raise BackendDisconnectedError(f"smd_read_failed:errno_{exc.errno}") from exc
        if not chunk:
            raise BackendDisconnectedError("smd_eof")

        self._buf.extend(chunk)
        records: List[Dict[str, Any]] = []
        # Parse complete H4 HCI event packets (0x04 <evt> <len> <params...>)
        while len(self._buf) >= 3:
            if self._buf[0] != HCI_EVENT_PKT:
                del self._buf[0]
                continue
            param_len = self._buf[2]
            pkt_len = 3 + param_len
            if len(self._buf) < pkt_len:
                break
            pkt = bytes(self._buf[:pkt_len])
            del self._buf[:pkt_len]
            records.extend(parse_hci_le_adv_packet(pkt, backend=self.backend_name))
        return records

    def stop(self) -> None:
        fd = self._fd
        self._fd = None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


class AndroidCliPassiveScanner(PassiveBleScanner):
    """Read-only Android ``dumpsys bluetooth_manager`` observer.

    Android 11 ``dumpsys bluetooth_manager`` exposes adapter state and active
    framework scan telemetry without altering Bluetooth power state. It never
    fabricates advertisements if none are present in dumpsys output.
    """

    backend_name = BACKEND_ANDROID_CLI

    def __init__(
        self,
        *,
        dumpsys_bin: str = "/system/bin/dumpsys",
        poll_interval: float = 2.0,
    ) -> None:
        self.dumpsys_bin = dumpsys_bin
        self.poll_interval = poll_interval
        self._last_poll = 0.0
        self._running = False

    def start(self) -> None:
        if not os.path.exists(self.dumpsys_bin):
            raise BackendDisconnectedError("dumpsys_binary_missing")
        self._running = True

    def poll(self, timeout: float = 0.5) -> List[Dict[str, Any]]:
        if not self._running:
            raise BackendDisconnectedError("android_cli_stopped")
        now = time.monotonic()
        if now - self._last_poll < self.poll_interval:
            time.sleep(min(timeout, 0.2))
            return []
        self._last_poll = now
        try:
            proc = subprocess.run(
                [self.dumpsys_bin, "bluetooth_manager"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
        except OSError as exc:
            raise BackendDisconnectedError(f"dumpsys_failed:{exc}") from exc
        if proc.returncode != 0:
            raise BackendDisconnectedError(f"dumpsys_exit:{proc.returncode}")
        # Confirm service is still alive; never invent advertisements.
        _ = parse_dumpsys_bluetooth_state(proc.stdout or "")
        return []

    def stop(self) -> None:
        self._running = False


def build_scanner_for_backend(
    backend_name: str,
    discovery_report: Dict[str, Any],
    *,
    socket_factory: Callable[..., Any] = socket.socket,
) -> Optional[PassiveBleScanner]:
    """Instantiate the appropriate passive scanner for a verified backend."""
    b_info = (discovery_report.get("backends") or {}).get(backend_name) or {}
    details = b_info.get("details") or {}

    if backend_name == BACKEND_USB_OTG:
        usb_hcis = details.get("usb_hci_interfaces") or []
        if not usb_hcis:
            return None
        dev_id = int(usb_hcis[0].replace("hci", "")) if usb_hcis[0].startswith("hci") and usb_hcis[0][3:].isdigit() else 0
        return LinuxHciPassiveScanner(dev_id=dev_id, backend_name=BACKEND_USB_OTG, socket_factory=socket_factory)

    if backend_name == BACKEND_LINUX_HCI:
        hcis = details.get("hci_interfaces") or []
        if details.get("python_af_bluetooth_compiled") and hcis:
            dev_id = int(hcis[0].replace("hci", "")) if hcis[0].startswith("hci") and hcis[0][3:].isdigit() else 0
            return LinuxHciPassiveScanner(dev_id=dev_id, backend_name=BACKEND_LINUX_HCI, socket_factory=socket_factory)
        if details.get("btmon_binary"):
            return BtmonPassiveScanner(
                btmon_bin=details["btmon_binary"],
                interface=hcis[0] if hcis else None,
                backend_name=BACKEND_LINUX_HCI,
            )
        return None

    if backend_name == BACKEND_WCNSS_SMD:
        nodes = details.get("nodes") or {}
        # Prefer /dev/smd3 (event/data channel) if uncontested, else /dev/smd2
        for candidate in ("/dev/smd3", "/dev/smd2"):
            n_info = nodes.get(candidate) or {}
            if n_info.get("status") == "verified" and not n_info.get("holders"):
                return WcnssSmdPassiveScanner(device_path=candidate)
        return None

    if backend_name == BACKEND_ANDROID_CLI:
        dumpsys_bin = details.get("dumpsys_binary")
        if dumpsys_bin:
            return AndroidCliPassiveScanner(dumpsys_bin=dumpsys_bin)
        return None

    return None
