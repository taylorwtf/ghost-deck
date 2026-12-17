#!/usr/bin/env python3
"""lab_guard.py — Production safety guard for ghost-deck lab audits & experiments.

Enforces three invariants during any lab run inside deck/lab/:
1. Production telemetry paths (/root/deck/rf.db, /data/adb/edge-core/*,
   /root/deck/lte/ring/*, etc.) cannot be written, modified, or deleted.
2. Exclusive hardware interfaces (/dev/diag, /dev/at_usb0) cannot be opened
   and Wi-Fi driver con_mode sysfs cannot be written.
3. All five supervised production daemons from deck/deck_supervisor.py keep
   their original PIDs across the entire run and cannot receive SIGKILL/SIGTERM.

Zero external dependencies (Python 3.10+ stdlib only, offline-first).
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
from typing import Dict, Iterable, List, Optional, Sequence, Tuple


SUPERVISED_DAEMONS: Tuple[str, ...] = (
    "/root/deck/deck_server.py",
    "/root/deck/rf_collector.py",
    "/root/deck/lte/lte_watch.py",
    "/root/deck/lte_decode.py",
    "/root/deck/rf_watchdog.py",
)

# Directories where any write inside the tree is forbidden for lab tools.
PROTECTED_DIRS: Tuple[str, ...] = (
    "/data/adb/edge-core",
    "/root/deck/lte/ring",
    "/root/deck/lte/usb_ring",
)

# Individual production files that lab tools must never write or modify.
PROTECTED_FILES: Tuple[str, ...] = (
    "/root/deck/rf.db",
    "/root/deck/rf.db-wal",
    "/root/deck/rf.db-shm",
    "/data/local/deck.log",
    "/data/local/modem.jsonl",
    "/data/local/gnss.jsonl",
    "/data/local/sensors.jsonl",
    "/root/deck/modem_log_state.json",
    "/root/deck/watchdog.json",
    "/root/deck/watchdog.json.tmp",
    "/root/deck/deck_token",
    "/root/deck/ha_token",
    "/root/deck/deck_server.log",
    "/sys/module/wlan/parameters/con_mode",
    "/sys/module/prima/parameters/con_mode",
)

# Device nodes that must never be opened even read-only (single-open contention).
FORBIDDEN_OPEN_DEVICES: Tuple[str, ...] = (
    "/dev/diag",
    "/dev/at_usb0",
)

DEFAULT_LTE_STATE = "/data/adb/edge-core/lte_state.json"


class LabGuardError(PermissionError):
    """Raised when a lab tool attempts an unsafe production operation."""


def _path_variants(path: str) -> Tuple[str, str]:
    expanded = os.path.expanduser(str(path))
    ap = os.path.abspath(expanded)
    rp = os.path.realpath(expanded)
    return ap, rp


def _matches_dir(candidate: str, protected_dir: str) -> bool:
    p = os.path.normpath(protected_dir)
    c = os.path.normpath(candidate)
    return c == p or c.startswith(p + os.sep)


def is_forbidden_device(path: str) -> bool:
    """Return True if path resolves to a single-open hardware device node."""
    ap, rp = _path_variants(path)
    for dev in FORBIDDEN_OPEN_DEVICES:
        dev_ap, dev_rp = _path_variants(dev)
        if ap in (dev_ap, dev_rp) or rp in (dev_ap, dev_rp):
            return True
    return False


def is_protected_path(path: str) -> bool:
    """Return True if path targets any protected production file, directory, or device."""
    if not path:
        return False
    if is_forbidden_device(path):
        return True
    ap, rp = _path_variants(path)
    candidates = (ap, rp)

    for pdir in PROTECTED_DIRS:
        pdir_ap, pdir_rp = _path_variants(pdir)
        for cand in candidates:
            if _matches_dir(cand, pdir_ap) or _matches_dir(cand, pdir_rp):
                return True

    for pfile in PROTECTED_FILES:
        pf_ap, pf_rp = _path_variants(pfile)
        for cand in candidates:
            if cand in (pf_ap, pf_rp):
                return True

    return False


def assert_safe_output_path(path: str, allowed_root: Optional[str] = None) -> str:
    """Validate that an output path does not target production telemetry paths.

    Returns the normalized absolute path if safe; raises LabGuardError otherwise.
    """
    if not path or not str(path).strip():
        raise LabGuardError("Refusing empty output path.")
    if is_protected_path(path):
        raise LabGuardError(
            f"BLOCKED write to protected production path: {path!r}. "
            "Lab outputs must stay inside deck/lab/ or an isolated temp directory."
        )
    ap, rp = _path_variants(path)
    if allowed_root is not None:
        root_ap, root_rp = _path_variants(allowed_root)
        in_ap = _matches_dir(ap, root_ap) or _matches_dir(ap, root_rp)
        in_rp = _matches_dir(rp, root_ap) or _matches_dir(rp, root_rp)
        if not (in_ap and in_rp):
            raise LabGuardError(
                f"BLOCKED output path outside allowed lab root {allowed_root!r}: {path!r}"
            )
    return ap


def snapshot_daemons(
    proc_root: str = "/proc",
    daemons: Sequence[str] = SUPERVISED_DAEMONS,
) -> Dict[str, List[int]]:
    """Return a map of {daemon_path: [sorted matching PIDs]} from /proc/*/cmdline."""
    found: Dict[str, List[int]] = {d: [] for d in daemons}
    if not os.path.isdir(proc_root):
        return found
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return found

    for entry in entries:
        if not entry.isdigit():
            continue
        cmdline_path = os.path.join(proc_root, entry, "cmdline")
        try:
            with open(cmdline_path, "rb") as fh:
                raw = fh.read()
        except OSError:
            continue
        if not raw:
            continue
        cmd = raw.replace(b"\x00", b" ").decode("utf-8", "replace").strip()
        pid = int(entry)
        for daemon in daemons:
            if daemon in cmd and "python" in cmd:
                found[daemon].append(pid)

    for daemon in found:
        found[daemon].sort()
    return found


def read_diag_bytes(lte_state_path: str = DEFAULT_LTE_STATE) -> Optional[int]:
    """Passively read lte_state.json byte counter if present (never opens /dev/diag)."""
    try:
        with open(lte_state_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        val = data.get("bytes")
        return int(val) if isinstance(val, (int, float)) else None
    except Exception:
        return None


def snapshot_health(
    proc_root: str = "/proc",
    lte_state_path: str = DEFAULT_LTE_STATE,
    daemons: Sequence[str] = SUPERVISED_DAEMONS,
) -> Dict[str, object]:
    """Capture production daemon PIDs and passive DIAG byte count."""
    return {
        "ts": time.time(),
        "daemons": snapshot_daemons(proc_root=proc_root, daemons=daemons),
        "diag_bytes": read_diag_bytes(lte_state_path=lte_state_path),
    }


def compare_health(before: Dict[str, object], after: Dict[str, object]) -> Dict[str, object]:
    """Compare before/after snapshots to verify zero daemon restarts and zero DIAG drops."""
    b_daemons: Dict[str, List[int]] = before.get("daemons", {})  # type: ignore[assignment]
    a_daemons: Dict[str, List[int]] = after.get("daemons", {})  # type: ignore[assignment]

    restarts: List[Dict[str, object]] = []
    missing_after: List[str] = []

    for daemon, b_pids in b_daemons.items():
        a_pids = a_daemons.get(daemon, [])
        if b_pids != a_pids:
            restarts.append({
                "daemon": daemon,
                "pids_before": b_pids,
                "pids_after": a_pids,
            })
            if b_pids and not a_pids:
                missing_after.append(daemon)

    b_bytes = before.get("diag_bytes")
    a_bytes = after.get("diag_bytes")
    diag_dropped = (
        isinstance(b_bytes, int)
        and isinstance(a_bytes, int)
        and a_bytes < b_bytes
    )

    all_pids_unchanged = len(restarts) == 0
    return {
        "ok": all_pids_unchanged and not diag_dropped,
        "all_pids_unchanged": all_pids_unchanged,
        "restarts_detected": restarts,
        "missing_after": missing_after,
        "diag_bytes_before": b_bytes,
        "diag_bytes_after": a_bytes,
        "diag_bytes_dropped": diag_dropped,
        "before": b_daemons,
        "after": a_daemons,
    }


def guard_legacy_script(script_name: str, reason: str, alternative: str) -> None:
    """Fail-closed helper for quarantined legacy probe scripts."""
    msg = (
        f"[LAB-GUARD] REFUSED to run quarantined legacy script '{script_name}'.\n"
        f"Reason: {reason}\n"
        f"Safe alternative: {alternative}\n"
    )
    sys.stderr.write(msg)
    raise SystemExit(2)


def _write_sitecustomize(shim_dir: str, guarded_pids: Iterable[int]) -> None:
    """Write a runtime sitecustomize.py shim that blocks production writes and daemon kills."""
    pids_literal = repr(sorted(set(int(p) for p in guarded_pids)))
    protected_dirs_literal = repr(PROTECTED_DIRS)
    protected_files_literal = repr(PROTECTED_FILES)
    forbidden_devs_literal = repr(FORBIDDEN_OPEN_DEVICES)

    code = textwrap.dedent(f"""\
        # Auto-generated by deck/lab/lab_guard.py — blocks production writes & daemon kills.
        import builtins
        import io
        import os
        import sqlite3

        _PROTECTED_DIRS = {protected_dirs_literal}
        _PROTECTED_FILES = {protected_files_literal}
        _FORBIDDEN_DEVS = {forbidden_devs_literal}
        _GUARDED_PIDS = set({pids_literal})

        def _variants(p):
            s = os.fspath(p)
            if isinstance(s, bytes):
                s = s.decode("utf-8", "replace")
            return os.path.abspath(s), os.path.realpath(s)

        def _is_forbidden_dev(p):
            ap, rp = _variants(p)
            for d in _FORBIDDEN_DEVS:
                dap, drp = _variants(d)
                if ap in (dap, drp) or rp in (dap, drp):
                    return True
            return False

        def _is_protected(p):
            if _is_forbidden_dev(p):
                return True
            ap, rp = _variants(p)
            for d in _PROTECTED_DIRS:
                dap, drp = _variants(d)
                for cand in (ap, rp):
                    if cand == dap or cand.startswith(dap + os.sep) or cand == drp or cand.startswith(drp + os.sep):
                        return True
            for f in _PROTECTED_FILES:
                fap, frp = _variants(f)
                if ap in (fap, frp) or rp in (fap, frp):
                    return True
            return False

        def _check_write(p, op="write"):
            if _is_protected(p):
                raise PermissionError(f"[LAB-GUARD] Blocked {{op}} on protected production path: {{p!r}}")

        def _check_open(p, is_write):
            if _is_forbidden_dev(p):
                raise PermissionError(f"[LAB-GUARD] Blocked open on forbidden hardware device: {{p!r}}")
            if is_write and _is_protected(p):
                raise PermissionError(f"[LAB-GUARD] Blocked write open on protected production path: {{p!r}}")

        _orig_open = builtins.open
        def _guarded_open(file, mode="r", *args, **kwargs):
            if not isinstance(file, int):
                is_write = any(ch in str(mode) for ch in ("w", "a", "x", "+"))
                _check_open(file, is_write)
            return _orig_open(file, mode, *args, **kwargs)
        builtins.open = _guarded_open
        io.open = _guarded_open

        _orig_os_open = os.open
        def _guarded_os_open(path, flags, *args, **kwargs):
            write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
            _check_open(path, bool(flags & write_flags))
            return _orig_os_open(path, flags, *args, **kwargs)
        os.open = _guarded_os_open

        for _name in ("unlink", "remove", "truncate"):
            _orig = getattr(os, _name, None)
            if _orig is not None:
                def _make_single(fn, op_name):
                    def _wrapped(path, *args, **kwargs):
                        _check_write(path, op_name)
                        return fn(path, *args, **kwargs)
                    return _wrapped
                setattr(os, _name, _make_single(_orig, _name))

        for _name in ("rename", "replace"):
            _orig = getattr(os, _name, None)
            if _orig is not None:
                def _make_pair(fn, op_name):
                    def _wrapped(src, dst, *args, **kwargs):
                        _check_write(src, op_name)
                        _check_write(dst, op_name)
                        return fn(src, dst, *args, **kwargs)
                    return _wrapped
                setattr(os, _name, _make_pair(_orig, _name))

        _orig_sqlite_connect = sqlite3.connect
        def _guarded_sqlite_connect(database, *args, **kwargs):
            db_str = str(os.fspath(database)) if not isinstance(database, bytes) else database.decode("utf-8", "replace")
            is_ro_uri = kwargs.get("uri", False) and "mode=ro" in db_str
            if db_str != ":memory:" and not is_ro_uri:
                if db_str.startswith("file:"):
                    clean = db_str[5:].split("?", 1)[0]
                else:
                    clean = db_str
                _check_write(clean, "sqlite3.connect")
            return _orig_sqlite_connect(database, *args, **kwargs)
        sqlite3.connect = _guarded_sqlite_connect

        _orig_kill = os.kill
        def _guarded_kill(pid, sig):
            if pid in _GUARDED_PIDS:
                raise PermissionError(f"[LAB-GUARD] Blocked os.kill({{pid}}, {{sig}}) on supervised production daemon")
            return _orig_kill(pid, sig)
        os.kill = _guarded_kill
    """)
    with open(os.path.join(shim_dir, "sitecustomize.py"), "w", encoding="utf-8") as fh:
        fh.write(code)


def run_guarded_script(
    script_path: str,
    script_args: Sequence[str] = (),
    proc_root: str = "/proc",
    lte_state_path: str = DEFAULT_LTE_STATE,
    lab_data_dir: Optional[str] = None,
    timeout: Optional[int] = None,
) -> Tuple[int, Dict[str, object]]:
    """Run a Python lab script under production write-blocking and daemon PID monitoring."""
    if not os.path.isfile(script_path):
        raise FileNotFoundError(f"Lab script not found: {script_path}")

    for arg in script_args:
        if arg.startswith("/") and is_protected_path(arg):
            raise LabGuardError(
                f"BLOCKED CLI argument targeting protected production path: {arg!r}"
            )

    lab_root = os.path.dirname(os.path.abspath(__file__))
    data_dir = lab_data_dir or os.path.join(lab_root, "data")
    assert_safe_output_path(data_dir)
    os.makedirs(data_dir, exist_ok=True)

    before = snapshot_health(proc_root=proc_root, lte_state_path=lte_state_path)
    guarded_pids: List[int] = []
    for pids in before["daemons"].values():  # type: ignore[union-attr]
        guarded_pids.extend(pids)

    shim_dir = tempfile.mkdtemp(prefix="ghost_lab_guard_")
    try:
        _write_sitecustomize(shim_dir, guarded_pids)
        env = os.environ.copy()
        prev_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = shim_dir + (os.pathsep + prev_pp if prev_pp else "")
        env["GHOST_LAB_MODE"] = "1"
        env["GHOST_LAB_DATA_DIR"] = os.path.abspath(data_dir)

        cmd = [sys.executable, os.path.abspath(script_path), *script_args]
        proc = subprocess.run(cmd, env=env, timeout=timeout)
        rc = proc.returncode
    finally:
        shutil.rmtree(shim_dir, ignore_errors=True)

    after = snapshot_health(proc_root=proc_root, lte_state_path=lte_state_path)
    health = compare_health(before, after)

    if not health["ok"]:
        sys.stderr.write(
            "[LAB-GUARD] Production daemon health check FAILED after run: "
            + json.dumps(health, sort_keys=True)
            + "\n"
        )
        return (rc if rc != 0 else 3), health
    return rc, health


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run a deck/lab Python script with production path write-blocking "
        "and before/after supervised daemon PID checks."
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Isolated output directory exposed via GHOST_LAB_DATA_DIR (default: deck/lab/data)",
    )
    parser.add_argument(
        "--proc-root",
        default="/proc",
        help="Path to /proc for daemon health checks (default: /proc)",
    )
    parser.add_argument(
        "--lte-state",
        default=DEFAULT_LTE_STATE,
        help="Path to lte_state.json for passive DIAG byte check",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=None,
        help="Optional execution timeout in seconds",
    )
    parser.add_argument("script", help="Path to Python script to execute")
    parser.add_argument("script_args", nargs=argparse.REMAINDER, help="Arguments passed to script")

    args = parser.parse_args(argv)
    script_args = list(args.script_args)
    if script_args and script_args[0] == "--":
        script_args = script_args[1:]

    try:
        rc, _ = run_guarded_script(
            script_path=args.script,
            script_args=script_args,
            proc_root=args.proc_root,
            lte_state_path=args.lte_state,
            lab_data_dir=args.data_dir,
            timeout=args.timeout,
        )
        return rc
    except LabGuardError as exc:
        sys.stderr.write(f"[LAB-GUARD] {exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
