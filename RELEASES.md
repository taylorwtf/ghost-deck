## 2026.12.25.12 (2026-12-25 23:34 MST)
- #1010 Catch BaseException in atomic_write_text to unlink temp files 
- #1007 Fix RTL-SDR transmitter fixture fields in test_rf_room_map.py 
- #1006 Gate FMCW sweeps with in-band dechirped edge ratios 
- #1004 Harden RestBridge WebSocket lifecycle and event parsing 
- #1003 fix(mainline_probe): defer runtime dir creation and add host fallback 
- #1001 Allow non-zero su probes in QCSuper ADB root fallback 
- #1000 Fix amap layout entity merge, server cache, and card write guard 
- #999 Fix RTL-SDR transmitter identity fields in test_rf_room_map backward-window test 
- #998 Guard HUD scope history reset on continuous Time Machine playback ticks 
- #997 Derive HUD scope marker and callout geometry from plot headroom 
- #995 Add narrow band label tier and width clamp to boot spectrum 
- #993 Acquire rfmap.lock before live Wi-Fi sampling in worker main 
- #992 Validate radiotap RSSI bounds, 802.11 frames, and link type 
- #991 scout_ingest: use monotonic timing and guard dedup key updates 
- #990 Track monotonic reference age and reject clock steps in LanNtpServer 

## 2026.12.25.11 (2026-12-25 22:36 MST)
- #989 Harden RTL-SDR Gate 1 and Gate 2 checks 
- #988 Unify HUD signal validity and count only active carriers 
- #987 Render HUD peak caps on local maxima with bin-clamped width 
- #984 Guard map undo to edit mode and revert canceled tray drags 
- #983 Separate pointercancel handling and guard pointer IDs in AMap 
- #982 Merge remote-tracking branch 'origin/main' into stitch/fix-contact-drawer-fetch-errors-jm0
- #978 fix(qcsuper): filter ADB USB probing by serial/state and fix bridge preexec_fn 
- #977 Smooth block power and trim outer edges in CW steady-state isolator 
- #976 Reset optical motion history across outages and camera switches 
- #975 Scope telephony parser to live per-phone state and active registration 
- #974 Merge branch 'main' into stitch/group-rtl-sdr-rssi-variance-by-transmitter-jm0-2b2aa40f-c7
- #973 Merge branch 'main' into stitch/rf-room-map-backward-window-reads-jm1-681ccfa3-fe1f-49a2-9
- #972 Fix status reporting, thread signals, and rollback in wifi_monitor_probe.py 
- #970 Invalidate ambient scan cache on errors and block stale replay 
- #967 fix(rf_collector): invoke /system/bin/dumpsys directly with Android PATH and exi 

## 2026.12.25.10 (2026-12-25 21:40 MST)
- #966 Reset HUD waterfall timestamp on pause and guard unmonitored gaps 
- #964 Register #spk, #phyBig, and #dwC in CANVAS_CFG with DPR sizing 
- #962 fix(amap): hide closed sheet from focus, disable controls, and reset stage scrol 
- #960 Replace index-spaced HUD sparklines with time-projected SVG paths and gap breaks 
- #958 Merge branch 'main' into stitch/fix-pxtounit-scaling-and-clamp-viewbox-jm1-3fc411b2-fa5d-4
- #957 Derive HUD scope clip from baseNear and use compact band labels 
- #956 Verify battery guard startup via readiness file handshake and PID liveness 
- #954 Use shared wrapping CSS ledger rows across Provenance Vault, Presence Ledger, an 
- #952 Anchor status toast to viewport below 1280px and reset hide timer 
- #951 Clamp RF spectrum Gaussian skirts to band dividers 
- #948 Settle radiotap before link-up and retry STA restore in Prima monitor probe 

## 2026.12.25.9 (2026-12-25 20:08 MST)
- #947 Enforce max gap, standby breaks, and minimum sample count in verify_gravity 
- #946 Include security events with rule styling and marker inspection in Spectrum Fiel 
- #945 Filter STANDBY and warmup frames in rf_room_map.py 
- #945 Merge branch 'main' into stitch/filter-rf-room-map-standby-warmup-jm1-36d1f037-0fe4-4182-9

