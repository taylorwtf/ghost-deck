## 2026.12.25.7 (2026-12-25 09:50 MST)
- #942 Merge branch 'main' into stitch/gate-animations-dimmable-lights-offline-jm1-5983664d-7964-
- #941 Merge branch 'main' into stitch/fmcw-snr-gating-normalize-amplitude-jm1-41b650bf-29ca-408e

## 2026.12.25.6 (2026-12-25 08:15 MST)
- #940 Merge remote-tracking branch 'origin/main' into stitch/fix-hud-scope-callout-layering-jm0-
- #938 Add NTP reference TTL, finite guards, and thread liveness checks 

## 2026.12.25.5 (2026-12-25 06:58 MST)
- #937 Validate estate battery and Mac sync telemetry 

## 2026.12.25.4 (2026-12-25 05:40 MST)
- #614 Merge branch 'main' into stitch/wifi-motion-observation-ring-buffer-jm1-60844f75-b790-4a01
- #612 Merge branch 'main' into stitch/fix-sensor-daemon-reads-metadata-timing-jm1-8e3863f3-81f0-
- #935 Wait for radiotap interface settle before tcpdump capture 
- #934 Merge branch 'main' into stitch/fix-mired-to-kelvin-clamp-bar-jm1-60ca61ed-0631-49d2-ba4d-
- #933 Fix ADB GPS location parsing for signed fixes and exit status 
- #932 Check boot callout box intervals and widen left axis margin 
- #931 Add bidirectional label slots and frequency tick clamping in buildField 
- #930 Merge branch 'main' into stitch/fix-drawfx2-calendar-days-hour-headers-jm1-fd9b895a-9104-4
- #928 Prefer input-channel SI scaling for dual-channel IIO barometers 
- #927 Validate weather.home state and numeric metrics in map header 
- #926 Merge remote-tracking branch 'origin/main' into stitch/fix-tschart-ticks-zero-span-axis-jm
- #924 Merge remote-tracking branch 'origin/main' into stitch/fix-presence-grid-column-widths-jm1
- #923 Merge remote-tracking branch 'origin/main' into stitch/fix-wifi-heatmap-join-and-5ghz-rend
- #922 Merge remote-tracking branch 'origin/main' into stitch/fix-spectrum-overlays-and-watch-key
- #921 Harden kmsg_fallback with O_NOFOLLOW, O_NONBLOCK, and fstat type checks 
- #920 Update HUD waterfall browser tests for responsive canvas sizing 
- #917 Fix #opCanvas aspect ratio distortion and #opBio clipping in flex dock 

## 2026.12.25.3 (2026-12-25 03:53 MST)
- #916 Merge remote-tracking branch 'origin/main' into stitch/prioritize-hud-scope-callouts-jm0-3
- #915 Merge branch 'main' into stitch/fix-operator-portrait-unavailable-on-error-jm1-bde8e6a6-f6

## 2026.12.25.2 (2026-12-25 02:22 MST)
- #913 Merge branch 'main' into stitch/fix-rfmap-worker-lock-failure-reason-jm0-e34d14bb-937d-404

## 2026.12.25.1 (2026-12-25 01:05 MST)
- #912 Sort RTL-SDR capture logs by recency and active mode in rf_room_map 
- #909 Merge branch 'main' into stitch/harden-operator-generation-guards-jm1-760713a1-3e20-4921-9

## 2026.12.24.12 (2026-12-24 23:53 MST)
- #908 Omit unmapped LTE cells from HUD scope instead of 1950 MHz fallback 
- #907 Clear staged alert cooldowns during WD_RESET baseline reset 

## 2026.12.24.11 (2026-12-24 21:25 MST)
- #901 Scale boot splash stage for 1280-1480px viewports and sync pTop bounds 
- #899 Merge remote-tracking branch 'origin/main' into stitch/fix-tabs-and-wide-unicode-wrapping-

## 2026.12.24.10 (2026-12-24 17:49 MST)
- #897 Gate ACT and FX fetchers on HTTP status and payload shape 
- #896 Merge remote-tracking branch 'origin/main' into stitch/fix-cpu-cores-and-sysfs-telemetry-j
- #895 Validate 0-100 battery capacity bounds in probe and BatteryGuard 
- #894 Merge branch 'main' into stitch/sort-ring-files-by-mtime-desc-jm1-df5fe0f5-7bb5-4e56-8f99-

## 2026.12.24.9 (2026-12-24 15:33 MST)
- #893 Close WebSocket and pause renders/polling when hidden; add kiosk wake grace 
- #892 fix(battery_guard): update guard.state during exception cleanup 

## 2026.12.24.8 (2026-12-24 14:16 MST)
- #891 Add O_NONBLOCK to safe_write_text and test FIFO targets 

## 2026.12.24.7 (2026-12-24 12:28 MST)
- #611 test_wifi_monitor_probe: pass _safe_kwargs after main merge 
- #610 Merge branch 'main' into stitch/fix-unassociated-scan-on-signal-poll-fail-jm1-20fd501d-451
- #889 Harden rotation locks inline in PIL guard and deck watchdog 
- #888 Validate finite timing inputs across power_profile modules 
- #887 Merge branch 'main' into stitch/split-wake-events-telemetry-overhead-jm1-7762eb05-b460-4e9
- #886 Merge remote-tracking branch 'origin/main' into stitch/responsive-canvas-sizing-hit-tests-
- #885 rfmap: recompute room perturbations and enforce baseline epoch provenance 
- #884 Add /system/bin PATH and exit checks for Android subprocess calls 
- #883 Merge branch 'main' into stitch/fix-lamp-brightness-drag-threshold-jm1-38d6433a-73e7-4090-
- #882 Isolate anomalous rates from RollingRateDetector baseline 
- #881 Validate SDU response flags and client ID in QMI transaction matching 
- #880 Isolate steady-state CW frames before PSD analysis in active mode 
- #879 fix(amap): bound reflex vertex drags and restore 8px vertex deadzone 
- #878 Flatten line breaks and close ANSI SGR in terminal layout 
- #877 Restore PMIC charging when guard toggle turns off a dead daemon 
- #876 Merge branch 'main' into stitch/fix-etag-invalidation-refresh-fallback-jm0-b49c44e1-dec7-4

## 2026.12.24.6 (2026-12-24 11:44 MST)
- #875 Merge remote-tracking branch 'origin/main' into stitch/gate-light-sheet-colour-reachabilit
- #874 fix(amap): add FileReader fallback and Blob.prototype.text polyfill for Chrome 56 import 

## 2026.12.24.5 (2026-12-24 10:38 MST)
- #873 Cluster perturbed links by perturbation magnitude correlation 
- #870 Add symmetric pixel-scaled hit-testing to Spectrum Field 

## 2026.12.24.4 (2026-12-24 08:36 MST)
- #868 Catch HTTPException and URL parse errors in net_mesh_probe HTTP helpers 
- #867 Track iptables loopback guard rule ownership with comment tags 

## 2026.12.24.3 (2026-12-24 07:11 MST)
- #866 Align lamp brightness drag threshold with 8px pointer arming distance 
- #865 net_mesh_probe: defer mid-teardown signals and commit _torn_down after cleanup 
- #864 Clean up tray drag listeners on cancel, mode exit, and destroy 
- #863 Preserve placed lamps, persist hidden entities, and guard null attributes 

## 2026.12.24.2 (2026-12-24 05:13 MST)
- #861 Compute 3D elevation ratio from unweighted norm_perturbation 

## 2026.12.24.1 (2026-12-24 04:20 MST)
- #859 Guard net_mesh_probe JSONL writes and preserve default reports 
- #858 docs: refresh README.md to match current 9-tab UI, stack, and repo layout 
- #853 Merge remote-tracking branch 'origin/main' into stitch/expand-scope-header-wrap-breakpoint
- #851 Harden GNSS graduation soak and safety gates 
- #850 Trap SIGHUP for clean power profile and PMIC restoration 
- #849 Gate Stage 2B HTB execution and qdisc teardown on Stage 2A verification 
- #848 Halt RTL-SDR capture on RSS ceiling breach and reject negative device index 
- #847 Filter +CME and +CMS error lines in AT response parser 
- #845 Merge branch 'main' into stitch/diag-sync-and-background-gps-polling-jm1-d47f287d-da9b-49c
- #596 Update rf_collector main-loop monotonic/wall mocks after merging main 
- #498 Merge branch 'main' into stitch/fix-make-arg-quoting-and-vermagic-parity-jm1-528ad48a-da47
- #844 Guard map keydown shortcuts in editable fields and dialogs 
- #841 Update hudScopeLoop Node test harness globals after merging main 
- #840 Merge remote-tracking branch 'origin/main' into stitch/spectrum-field-label-bounds-collisi
- #839 Fix pycrate_asn1dir.RRCLTE import check and harden wheel fallback 
- #838 Harden PySerial startup checks and HDLC frame buffering 
- #837 Plot contact last-seen recency and bound cellcounts on HUD timeline 
- #836 Merge branch 'main' into stitch/fix-lte-decode-live-sim-state-jm0-8248690a-420c-4b2d-8d52-
- #835 Merge branch 'main' into stitch/fix-sensor-orientation-time-window-jm0-b535881b-9d0d-499d-
- #833 Merge branch 'main' into stitch/isolate-fmcw-active-sweeps-jm1-7dacd9c0-a041-4746-8e79-a3a
- #831 Merge branch 'main' into stitch/flush-hud-scope-buffers-on-tm-transitions-jm1-d9b23a73-e81
- #830 Merge branch 'main' into stitch/fix-rfmap-worker-signal-teardown-jm0-905ca3b5-06d4-413d-82
- #829 fix(prima_monitor_probe): add sysfs settle polling and transient socket retry 
- #827 Merge branch 'main' into stitch/fix-verify-shutdown-cleanup-fail-closed-jm1-d1e07760-ed27-
- #826 Merge branch 'main' into stitch/fix-spark-phy-diag-gap-thresholds-jm0-979f4e0c-7b74-40a5-8
- #825 Merge branch 'main' into stitch/reject-non-ascii-boot-token-bytes-jm0-dad6eb81-168b-40b7-9
- #824 Merge remote-tracking branch 'origin/main' into stitch/fix-switch-payloads-and-light-color
- #823 Merge branch 'main' into stitch/fix-stage2-mocks-test-boot-mounts-jm1-3fb8041d-9729-409b-a
- #822 Merge branch 'main' into stitch/fix-usb-diag-ring-manifest-filters-jm1-aba3e975-403d-4c26-
- #821 Merge branch 'main' into stitch/fix-usb-current-override-bounds-jm0-fa8ec343-2584-4b06-951

## 2026.12.23.3 (2026-12-23 16:50 MST)
- #820 Merge branch 'main' into stitch/guard-stage2-kmsg-log-symlinks-fifos-jm1-fc658d78-b421-4ff
- #811 Merge branch 'main' into stitch/migrate-css-font-sizes-to-rem-jm0-c4859a4e-4165-400f-aa73-
- #811 Merge remote-tracking branch 'origin/main' into stitch/migrate-css-font-sizes-to-rem-jm0-c
- #808 Merge branch 'main' into stitch/raise-oserror-for-lock-io-failures-jm0-31b34a4c-20cd-4bbb-
- #807 Merge branch 'main' into stitch/skip-modem-probe-report-overwrites-jm0-7daa4abc-18d7-4434-
- #806 Merge branch 'main' into stitch/fix-chroot-sshd-restart-supervision-jm1-53609640-3869-4fed

## 2026.12.23.2 (2026-12-23 12:30 MST)
- #803 Merge branch 'main' into stitch/gnss-logger-backoff-throttling-jm0-6f655137-5e06-4a67-a09a
- #799 Merge branch 'main' into stitch/validate-snapshot-paths-harden-sysfs-writes-jm1-5c93ce4b-1
- #796 Merge branch 'main' into stitch/guard-scene-row-clicks-and-state-jm0-406d8f67-c26c-421e-89
- #791 Merge branch 'main' into stitch/preserve-fleet-node-wifi-state-jm0-df7f3ad6-4c92-40f3-9e52
- #790 Merge branch 'main' into stitch/validate-layout-imports-and-startup-paint-jm0-1edff61d-928
- #789 Support pre-registered WireGuard key files and validate remote peer flags 
- #791 Merge remote-tracking branch 'origin/main' into stitch/preserve-fleet-node-wifi-state-jm0-
- #790 amap: validate layout imports before saving and guard startup paint 
- #437 Merge branch 'main' into stitch/map-voice-opt-in-drop-remote-fallback-jm1-03d74b41-66e4-49
- #430 Guard non-finite sparkline RSSI values and decimate filtered samples 
- #788 Harden vault sentinel soak and Gate 2 checks to fail closed 
- #787 Merge remote-tracking branch 'origin/main' into stitch/filter-usb-ring-captures-hide-part-
- #785 Normalize fieldLoop pulse phase for negative clock skew and restart loop on layer toggles 
- #784 Verify login tokens via /api/version and guard SQLite GET handlers 
- #783 Anchor wheel zoom origin to clamped width scale ratio 
- #782 Fail closed on unplugged USB sysfs and guard probe cleanup signals 
- #781 Inspect window DLFs before trimming and bound capture logs 
- #779 Make DIAG probe signal handling lock-free and gate report writes 
- #778 Guard GNSS standby writes behind exclusive lock 
- #777 gnss_probe: reset reconnect backoff only after decoded GNSS frame 
- #776 Fix HUD waterfall two-pass lock painting and pause/stale scroll gating 
- #774 Project inner HUD terrain plot and preserve 2.5D perspective during boot morph 
- #772 Merge remote-tracking branch 'origin/main' into stitch/require-absolute-boot-lib-paths-jm0
- #770 Harden mkdir rotation lock with monotonic time, PID liveness, and ownership checks 
- #769 Reclaim legacy SQLite freelist bloat and enable incremental auto_vacuum 
- #766 Merge remote-tracking branch 'origin/main' into stitch/harden-boot-trust-checks-jm0-739807
- #764 Merge remote-tracking branch 'origin/main' into stitch/fix-rfdb-explicit-insert-columns-jm

## 2026.12.23.1 (2026-12-23 08:02 MST)
- #429 Fix Chrome 56 map layout inset fallback and deck fetch credentials 
- #428 Merge branch 'main' into stitch/fix-sntp-unpacking-and-logging-jm0-b8a09da8-a823-4624-94ce
- #762 Harden watchdog log creation, rotation, and kmsg writes 
- #761 Fix relationship graph empty state, sparse fallback, and node/label overlap 
- #760 Harden PIL log rotation and file trust checks 
- #758 Anchor TSChart time ticks to wall-clock time 
- #757 Verify signing key and ledger chain integrity before sealing 
- #756 Exclude unreachable lights from room and tray lit state 
- #754 Apply ZYX Euler kinematics and roll wrapping in 9-DOF fusion filter 
- #753 Guard non-blocking evdev reads and verify readable sensor nodes 
- #749 Partition PHY/MIB buffers by node and fix USB ring_manifest migration 
- #748 Align RFMap Gate 2 with scorer standby and calibration eligibility 
- #747 Gate Band Waterfall NOW bars by recency and reject non-finite RSSI 
- #746 Fix deck_cycle.py argv prefix matching, signal guards, and CLI validation 
- #745 Validate finiteness and bounds in signal poll and frequency parsers 
- #744 Fix wifi_phy_probe timeout status, stopped sweep writes, and shutdown pruning 
- #742 Add shared IEEE 802.11 freq_to_chan helper for 2.4/4.9/5/6 GHz 

## 2026.12.22.5 (2026-12-22 20:14 MST)
- #406 Update fm() regex in test_siglab_dropdown.py after merging main 
- #740 Align 24h insights window to 24 clock hours and cap dwell_h 
- #739 Deduplicate multi-node Wi-Fi rows per BSSID by recency in rf_watchdog 
- #738 Isolate per-equipment DIAG errors and skip initial all-zero masks 
- #736 Fix HDLC overflow framing, truncated DIAG payloads, and IPv6 loopback in lte_phy_tap 
- #734 Enforce scoped fleet ingest tokens, node guards, and batch caps 
- #733 Add Blackman-Harris CW analysis and FMCW dechirp range-Doppler pipeline 
- #732 Validate intermediate $CH/root directory in verify_chroot_paths 
- #731 Fix terminal_layout wrapping, tab, ANSI, and mark bugs 
- #729 Subtract only absorbed kernel slew in LanNtpServer 
- #728 Enforce umask 077 in bcb_log file appends 
- #727 optical_probe: deduplicate unchanged Camera2 bridge frames across witness and consumers 
- #724 Decouple Scout polling failures and harden GNSS fix freshness 
- #723 Add RFMap Gate 3 soak runner and harden soak gate validation 
- #722 Latch MotionDetector warmup and decouple post-warmup variance 
- #721 Enforce stationary tilt guard in RF room map calibration and calibrated inference 
- #719 fix(rfmap): wait for fresh wpa scans and track scan freshness 
- #718 boot: respect PMIC USB current negotiation and gate opt-in override 
- #717 Gate heartbeat probes on config and close sockets 
- #716 Gate Stage 2 usb_pull launch on auth mount and preserve TRUST_ERR 
- #715 Harden QCSuper DIAG utility modules and CLI file helpers 
- #713 Remove synthetic probe-only entries from Wi-Fi atlas 
- #712 Validate and recover malformed USB pull tokens in boot scripts 
- #711 Use explicit per-version LTE RRC tables without v9 inheritance 

## 2026.12.22.4 (2026-12-22 17:15 MST)
- #706 Add pre-flight cap guard and single-instance flock lock to usb_pull.py 
- #703 Extract shared prima con_mode safety and lock module 

## 2026.12.22.3 (2026-12-22 15:24 MST)
- #702 Repair drifted metadata on existing /data/misc/adb directory 
- #701 Require Magisk ramdisk verification in boot/patch-boot-adb-keys.sh 

## 2026.12.22.2 (2026-12-22 12:06 MST)
- #682 Merge remote-tracking branch 'origin/main' into stitch/usb-evictions-single-file-tamper-ch
- #669 Promote terminal_layout to deck/ with ANSI safety, boxes, and narrow fixes 
- #668 Enforce umask 077 on host log creation 
- #665 Merge branch 'main' into stitch/track-post-launch-daemon-restarts-jm1-d1d2daf5-b93f-49f0-9
- #660 Merge remote-tracking branch 'origin/main' into stitch/fix-qc-utc-and-harden-chronometer-j
- #657 Add voice URL setting and custom-element unmount cleanup 
- #656 Merge remote-tracking branch 'origin/main' into stitch/remap-android-bridge-axes-jm1-9d165
- #653 fix(talk_ptt): reset touch slots on stop and SYN_DROPPED with source tracking 
- #652 Harden RFMap graduation gates and add opt-in soak guardrails 
- #651 Fix rf_room_map scoring, tilt gating, baseline guard, and bss_phy query 
- #650 Merge branch 'main' into stitch/bind-mount-usb-pull-token-dir-jm0-94c35fa8-1c09-4c05-a03e-
- #649 Verify boot library trust before sourcing in bcb_hygiene.sh 
- #637 Merge branch 'main' into stitch/sensor-daemon-supervision-health-jm1-60bc8f50-8bd6-4e4c-80
- #631 Merge remote-tracking branch 'origin/main' into stitch/add-rfdb-node-id-and-fleet-api-jm0-
- #624 Fail fast on wpa_ctrl timeouts and stop signals in BSS loop 

## 2026.12.22.1 (2026-12-22 00:32 MST)
- #622 Preserve persisted baseline snapshot and add CLI --restore mode 
- #621 fix(battery_guard): restore charge_value on exit and surface restore failures 
- #619 Add pull-based wireless adb Scout cellular and GNSS collector 
- #617 Modernize fleet census daemon and tether diagnostics 
- #613 Add dedicated context-managed live WPA sampler for rfmap 

## 2026.12.21.6 (2026-12-21 21:16 MST)
- #606 Stage exports atomically with partial status and supervisor retries 
- #605 Bind-mount dedicated USB pull token directory read-only into chroot 
- #603 Implement tiered size-cap pruning with recency floor and incremental vacuum 
- #599 Merge branch 'main' into stitch/sweep-orphan-part-files-and-sync-errors-jm0-ce9f0e19-a87a-

## 2026.12.21.5 (2026-12-21 20:06 MST)
- #595 Enrich LTE event payloads and add field_bundle key resolution 
- #594 fix(vault_sentinel): fix trace_pipe reads, split-line buffering, and OOM delta reporting 
- #593 Unify RF canvas charts with shared strict-ES5 time-series renderer 

## 2026.12.21.4 (2026-12-21 18:59 MST)
- #590 Translate upstream HA auth errors and verify Deck auth realm 
- #589 Unify spectrum projection with a shared ES5 band table 
- #586 chronometer: switch ingest_gnss_stream_bytes to demux_gnss_stream 
- #585 Harden vault_sentinel JSONL epoch rollover and symlink verification 
- #584 Merge remote-tracking branch 'origin/main' into stitch/kiosk-ws-post-liveness-sleep-guard-
- #582 Add QCSuper framing guards, snaplen enforcement, and instance-scoped SIB state 
- #581 Guard proxy mode in RestBridge.saveLayout for local saves 
- #580 Throttle fieldLoop cadence and repaint only 2px scanline when idle 
- #579 Reconcile tray and chip DOM nodes in place 
- #578 Harden sensor_probe offline APK build, bind-mount ownership, and bridge discovery 
- #577 Validate DLF frames, preserve timestamps, and fix GPS caching in JSON-geo 

## 2026.12.21.3 (2026-12-21 15:42 MST)
- #576 Prune prior RTL-SDR capture sessions and make signal shutdown interruptible 
- #575 Validate DIAG log-mask replies and isolate per-equipment errors 
- #574 Sync tinycap startup in hf_sweep and validate RX carriers early 
- #573 optical_probe: install signal handlers before lock and align V4L2 checks 
- #572 lab(net_mesh_probe): add TOS-marked loopback peer server and pre-connect IP_TOS 
- #570 Validate SIB-mask header and payload length in parse_ext 
- #569 Add iptables-legacy fallback and idempotent loopback guard checks 
- #566 Rebuild ARM64 adb_bridge with portable NDK build, manifest, and freshness gates 

## 2026.12.21.2 (2026-12-21 14:40 MST)
- #572 lab(net_mesh_probe): add TOS-marked loopback peer server and pre-connect IP_TOS 
- #570 Validate SIB-mask header and payload length in parse_ext 
- #569 Add iptables-legacy fallback and idempotent loopback guard checks 
- #566 Rebuild ARM64 adb_bridge with portable NDK build, manifest, and freshness gates 

## 2026.12.21.2 (2026-12-21 13:36 MST)
- #565 Wait for USB hot-plug and clamp GNSS capture backoff sleeps to deadline 
- #564 Harden modem_ctrl_probe Stage 2 and allowlist SMD AT ports 
- #563 Fix retry, error logging, and empty frame handling in QCSuper USB connectors 
- #562 Harden monitor probe socket bring-up, OSError handling, and restore checks 

## 2026.12.21.1 (2026-12-21 11:59 MST)
- #561 fix(kernel_tier1): inspect uncompressed ramdisk and pair magiskboot -n flags 
- #560 Remove stale KMSG_PATH assignments in Section 15 tests 
- #556 Merge remote-tracking branch 'origin/main' into stitch/fix-usb-pull-max-files-after-filter
- #555 test(boot): remove stale KMSG_PATH assignments in Stage 2 probe tests 
- #554 Separate WebSocket slot pool and guard 503 responses 
- #552 Add shared stdlib terminal layout utility with tiered fallbacks 
- #550 Normalize README ASCII diagrams to 80 columns and align tree comments 
- #549 Align README architecture box rows to 68 columns and add regression test 
- #548 Decode VHT CCFS0 and CCFS1 fields in wifi_phy_probe.parse_ies 
- #547 Merge remote-tracking branch 'origin/main' into stitch/fix-motion-detector-baseline-std-jm
- #546 Fail closed on empty cpufreq glob and roll back partial governor writes 
- #545 Serialize lte_decode with flock, propagate errors, and guard DECODE NOW 

## 2026.12.20.3 (2026-12-20 22:35 MST)
- #363 Merge branch 'main' into stitch/fix-qcsuper-dlf-length-bounds-jm1-c6d895d0-a79d-49fc-a3cb-
- #543 Merge remote-tracking branch 'origin/main' into stitch/fix-parse-bss-beacon-ie-dbm-bounds-
- #541 Merge remote-tracking branch 'origin/main' into stitch/harden-wifiscan-bind-mount-jm1-2a21
- #540 Run VACUUM at most once after batched SQLite size pruning 
- #539 Restore deck_supervisor.py launch in Stage 1 boot hook 
- #532 Decouple HUD scope peak decay and ridge shifts from frame rate 
- #530 Merge branch 'main' into stitch/provision-usb-pull-token-and-auth-state-jm1-7dba6940-c82d-
- #528 Add ADB-safe zero-rebuild con_mode=4 prima monitor probe to kernel_tier1 
- #527 Merge remote-tracking branch 'origin/main' into stitch/fix-keycode-sleep-binder-timeouts-j
- #526 Merge remote-tracking branch 'origin/main' into stitch/harden-boot-rotate-log-jm1-e639c273
- #525 Align flash-modem.sh remote verification with early-boot PIL rules 
- #524 Merge remote-tracking branch 'origin/main' into stitch/fix-watchdog-stage-cycle-mutations-
- #523 Merge remote-tracking branch 'origin/main' into stitch/fix-wifiscan-clock-and-row-validati
- #522 Merge remote-tracking branch 'origin/main' into stitch/remove-collector-bind-mount-vendor-
- #520 vault_sentinel: use append-only ledger with signed epoch checkpoints 
- #519 Harden optical probe parser, V4L2 discovery, and bridge validation 
- #518 chronometer: use single-shot kernel slew with safe fusion, locking, and UBX framing 
- #517 Merge remote-tracking branch 'origin/main' into stitch/harden-probes-alsa-lock-tx-duration

## 2026.12.20.2 (2026-12-20 22:03 MST)
- #516 Merge remote-tracking branch 'origin/main' into stitch/fix-rtl-sdr-pipe-io-rss-usb-checks-
- #509 Isolate fallback windows and fix hysteresis reasons in MotionDetector 
- #505 Add isolated 3D rfmap room occupancy model and Gate 1-4 graduation harness 

## 2026.12.20.1 (2026-12-20 21:02 MST)
- #503 Add isolated prima con_mode=4 radiotap capture probe 
- #501 Redirect QCSuper logs, protect active capture files, and bind adb_bridge loopback 
- #497 Throttle wifi_motion_lab state fsyncs and add battery shedding 
- #285 Decouple misc device UID allowlist from backup directory UID 
- #283 docs: align reconstruction triage table with boot scripts and deduplicate recovery section
- #494 Enforce zero-duration preflight exit in GNSS probe and capture loop 
- #491 Allow provenance-backed verified artifacts and catch QMI load errors 
- #489 Merge remote-tracking branch 'origin/main' into stitch/mount-full-sysfs-direct-battery-gua
- #487 Harden kernel_tier1 magiskboot unpack/repack, toolchain check, and Kconfig validation 
- #485 Centralize idempotent PMIC restoration in BatteryGuard.run 
- #482 fix(net_mesh_probe): validate interface routes, align sport u32 filter, and atomically syn
- #480 Isolate WireGuard loopback peer in an ephemeral network namespace 
- #478 modem_ctrl_probe: allow client connects to qmuxd-held qmux_socket endpoints 
- #476 fix(gnss_probe): unified UBX/NMEA stream demux, passive UBX C/N0, and fixType validation 
- #475 Split power_profile daemon lockfiles and migrate output to lab_runtime_dir 
- #474 Fix tinycap startup race in acoustic_probe and ultrasonic_modem 
- #472 Add Android SensorManager bind-mount bridge for sensor_probe 
- #471 Add offline Android Camera2 bridge helper for optical_probe 
- #470 Use non-blocking trace_pipe in vault_sentinel and fix TB-X704V SoC label 
- #469 Replace rtl_sdr capture output-cap stall with RotatingJsonlWriter 
- #466 Add stationary multi-BSSID RF room-map occupancy engine and bssid_vectors export 
- #465 Fix Wi-Fi PHY probe SOCK_DGRAM truncation and per-command socket churn 
- #455 Scope night mode filter off body and toggle body classes 
- #449 Align HUD oscilloscope axes and filter old timeline contacts 
- #447 Harden daemon lockfiles with O_NOFOLLOW and post-flock writes 
- #446 Merge branch 'main' into stitch/sync-log-rotation-locks-and-trust-checks-jm1-7a0335df-5503
- #440 Add FIELD retry scheduling, provenance guards, and server error handling 
- #439 Diff lamp SVG nodes and gradients in place in paintLamps 
- #436 Restore KMSG_PATH fallback, stderr redirection order, and KMSG regression checks 
- #435 Add socket timeouts and bounded concurrency to HTTP server 
- #433 fix(boot): align adb_keys ownership to system:shell and dir mode to 02750 
- #432 Add shared coordinate hit testing to HUD scope handlers 
- #431 Harden ha_proxy path allowlist, redirect blocking, and body caps 
- #425 Fix graph SSID matching and fallback edge symmetry 
- #416 Harden do_action controls and do_POST safety in deck_server.py 
- #415 Unify chunked SQLite pruning, add lab indexes, and stream exports 
- #410 Merge remote-tracking branch 'origin/main' into stitch/harden-rf-watchdog-alerts-daemon-he
- #404 Merge branch 'main' into stitch/fix-lte-watch-state-lock-diag-silent-jm1-a48ca501-e7da-496
- #398 Sanitize mWifiInfo parsing, filter sentinels, and persist vendor on dumpsys 
- #397 Merge remote-tracking branch 'origin/main' into stitch/insights-24h-buckets-on-demand-hist
- #396 Map LTE 0xB0C0 channels by header version with strict RRC dispatch 
- #391 Fix pagingRecordList lookup and PCCH CHOICE tuple traversal in page_count 
- #389 Use UTC datetimes for DLF reader timestamps 
- #388 Optimize /api/hists with single indexed query, bucketed downsampling, and compact JSON 
- #387 Guard SQLite cell writes on newly parsed RRC records 
- #383 Harden usb_pull.py path checks, state logging, and expose usb_pull_state.json via readf 
- #382 Fix QCSuper multi-RAT parsers, 3G SIB reassembly, and module dispatch isolation 
- #374 Remove simulation mode and add RestBridge backoff polling with offline guard 
- #372 Handle SIGTERM cleanly and flush capture files in QCSuper 
- #369 Fix presence cache clobber, fm() HTTP guards, and report watchlist 
- #367 Add primary keys and startup migration for watch and notes tables 
- #366 Align WATCHLIST_SEEN alert schema and cooldown 
- #365 Normalize Wi-Fi BSSID case across writers and field_bundle 

