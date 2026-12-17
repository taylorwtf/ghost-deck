# Quarantined Legacy Probe Scripts

These ad-hoc diagnostic scripts were moved out of `deck/` root because they previously:
- Sent `SIGKILL` to supervised production daemons (`lte_watch.py`, `qcsuper`, `lte_decode.py`), fighting `deck_supervisor.py` and causing zero-byte `/dev/diag` ring windows (`direct2.py`, `lte_restart.py`).
- Wrote directly into production `/root/deck/rf.db` and `/data/adb/edge-core/*.json` files (`ld_test.py`).
- Opened `/dev/at_usb0` directly without lab isolation (`atdrv.py`, `atdrv2.py`).

Every script in this folder now **fails closed** when invoked against production paths or live daemons.

## Safe Alternatives
- Hardware capability audit (passive, read-only): `python3 /root/deck/lab/audit/passive_audit.py`
- Safe production daemon restart: `python3 /root/deck/deck_cycle.py`
- Isolated experiment execution: `python3 /root/deck/lab/lab_guard.py /root/deck/lab/experiments/<script>.py`
