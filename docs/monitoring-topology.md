# Monitoring topology

Measured 2026-12-21. This is the baseline for Waves 2–4.

## Boot and process topology

Android init (PID 1) starts the Magisk service chain. The modules live under
`/data/adb/modules`:

| Layer | Component | Responsibility |
| --- | --- | --- |
| Android | init, PID 1 | Starts the Android and Magisk boot sequence |
| Magisk | `tb-x704v-sentinel-core` v2.2 | Core module loaded from `/data/adb/modules` |
| Magisk | `tb-x704v-stage2` v1.0 | Stage-2 module loaded from `/data/adb/modules` |
| Hook | `/data/adb/service.d/99-deck.sh` | Mounts proc/sys/dev, bind-mounts into the chroot, and launches supervision |
| Chroot | Real Ubuntu 22.04 | Runtime environment; this is not proot |

Inside the chroot, both supervisors run:

```text
Android init (PID 1)
  └─ Magisk modules in /data/adb/modules
      └─ /data/adb/service.d/99-deck.sh
          └─ real Ubuntu 22.04 chroot
              ├─ deck_watchdog.sh
              │   └─ deck_server.py
              └─ deck_supervisor.py
```

Hardware-gate deploys restart both supervisors together. The smoke test finds
the processes by `/proc` census, kills them, and relaunches both. `deck_server.py`
is a child of the watchdog.

## Dual-supervisor behavior

Both supervisors currently relaunch the same daemon set. This is intentional
legacy overlap and is a refactor target for later waves.

The Python supervisor records refusal state in memory with `_record_refusal` and
logs once per state change. It clears the key when the target recovers. The
shell watchdog previously emitted the same refusal on every loop.

The measured result was 12,662+ `REFUSED` lines, growing at about +3/min. The
emitter was the watchdog's non-deduping refusal logging. `ble_poll.sh` is
missing by design: it is in neither the repository nor the deploy bundle.

Wave 1 adds file-backed watchdog state at `.refusal_state`. The file stores one
`key<TAB>reason` line per refused target and is updated atomically when
possible. It also adds `DECK_WATCHDOG_INTERVAL`; the default remains 20 seconds.

## Known drift

This is a Wave 1.5 pipeline-side issue, not a device-side refactor:

| Artifact | md5 | Size | Launches |
| --- | --- | ---: | --- |
| Deployed `/data/adb/service.d/99-deck.sh` | `010aba2d` | 27,866 B | `deck_watchdog.sh` |
| Repo `boot/99-deck.sh` | `2f1775f5` | 48,818 B | `deck_supervisor.py` |

The smoke flow ships the hook but never installs it. The deployed hook has
therefore drifted from the repository hook and must be reconciled by the
pipeline-side work.

## Gate pipeline

The read-only pipeline map is:

```text
PR
  └─ experimental
      └─ software gate
          └─ gate.sh
              ├─ python3 -m unittest discover -s tests
              └─ test_watchdog_trust.sh (build host; no device)
                  └─ hardware gate
                      └─ ghost-stitch-deploy.sh
                          └─ smoke_chroot.sh (tablet)
                              ├─ install bundle
                              ├─ py_compile
                              ├─ provision token
                              ├─ kill + relaunch supervisors by /proc census
                              ├─ noauth-401
                              ├─ telemetry-200
                              ├─ estate
                              ├─ index
                              ├─ five-daemon census
                              └─ port 8400 → VERIFY_PASS
                                  └─ promote experimental → main
                                      └─ CalVer release
```

The hardware gate validates the deployed runtime and the software gate
validates the repository on the build host. They are complementary checks.

## KPI watch

A Mac cron runs every 30 minutes. It watches four loops:

| Loop | Scope | Notes |
| --- | --- | --- |
| KIOSK | Kiosk availability | Warn/critical thresholds are defined in the cron check |
| RF | Radio and collector health | The cumulative-counter check has a log-count quirk |
| POWER | Power and battery conditions | Warn/critical thresholds are defined in the cron check |
| DECKSERVER | Server endpoint health | Warn/critical thresholds include endpoint failures |

For RF, `grep -c` counts the whole log rather than only new events. The fix
stops the growth; rotation clears the accumulated count. This distinction is
important when interpreting a warning after the watchdog storm is fixed.

## Future-wave hooks

| Wave | Planned boundary |
| --- | --- |
| 2 | s6 in the chroot, with an argv-preservation contract |
| 3 | Mainline probe |
| 4 | s6 init, freedreno, and labwc |

The 3.18 kernel has zero `CONFIG_DRM`, so there is no compositor before the
mainline work. Wave 1 should therefore remain limited to supervision hardening
and its gate-visible tests.
