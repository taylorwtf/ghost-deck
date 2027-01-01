## 2026.12.31.6 (2026-12-31 23:48 MST)
- (no PR merges in this window)

## 2026.12.31.5 (2026-12-31 21:27 MST)
- #1412 Sort HERE NOW (#presNow) chips by descending peak RSSI 

## 2026.12.31.4 (2026-12-31 19:54 MST)
- #1409 Interpolate boot morph occlusion and unify local-maxima peak caps 
- #1408 Wire Time Machine replay and hover highlights into Relationship Graph 
- #1405 Enforce per-field 3GPP validation in LTE parity gate 
- #1403 Use 0.88 alpha for replay watch label pill to avoid 0.9 scanline match 

## 2026.12.31.3 (2026-12-31 06:49 MST)
- #1399 Enforce strict caps, safe rotation, and structured try_append errors in RotatingJsonlWrite
- #1398 Propagate transient SQLite errors from hist_bundle to /api/hist 
- #1397 Unify spectrum field watch source and invalidate cursor target cache 
- #1396 Add gate-aware /api/rfmap endpoint and opt-in /map/ RF MAP overlay 
- #1395 Clear HUD waterfall on reset and insert black gap rows on short absences 
- #1394 Reserve sweep chip clearance above boot canvas callouts 
- #1385 Guard ov.setAttribute in showDeckAuthPrompt for minimal DOM mocks 
- #1392 Add fallback overlay for selected graph labels in drawGraph 
- #1391 Harden output path, commit case, and git status guards in build_tier1.sh 
- #1389 Paint SLEEP waterfall top row after gap cutoff 
- #1387 Wire announceCanvasStatus into HUD scope keyboard navigation 
- #1386 Fix ES5 Band Waterfall replay projection, BSSID normalization, and RSSI validation 
- #1383 Align active_days_7d windows to seven local calendar days 
- #1382 Map errno.ELOOP to UNSAFE_SYMLINK in prima_con_mode.py 
- #1381 Guard operator async state and update active operator ID 
- #1380 Run paintRoomsDynamic before paintLamps on live updates 
- #1379 Enforce strict parameter validation and non-negative variance parsing in rf_room_map 
- #1378 Anchor packet timestamps to monotonic clock and guard RSSI bin rollover 
- #1377 fix(rfmap): track STANDBY reasons and gate state latching on append success 
- #1375 Normalize EYE cooldown keys in deck/index.html 

## 2026.12.31.2 (2026-12-31 00:43 MST)
- #1369 Add adaptive stride and vertical collision guard to Field time labels 

## 2026.12.31.1 (2026-12-31 00:05 MST)
- #1371 Gate unwatched scope callouts when watched locks overflow 
- #1370 Hoist waterfall hover crosshair and row border after the row loop 
- #1367 fix(prima_monitor_probe): send SIGINT before SIGKILL and fail closed on missing tcpdump su
- #1366 fix(rf_room_map): apply delta heading from baseline orientation with finite guards 

## 2026.12.30.6 (2026-12-30 23:32 MST)
- #1364 Paint graph focus ring on overlay, expand bounds, and prune stale key 
- #1362 Cache Spectrum Field cursor target past throttle and bound badge text 
- #1361 Harden build_tier1.sh with nested symlink checks, atomic manifests, and commit guards 
- #1360 Split HUD_GRID_OVL offscreen grid overlay above 2.5D RF terrain 
- #1359 Align scope occupancy gating, Wi-Fi band cutoffs, and header styling 
- #1357 Centralize interface validation and safe sysfs paths in prima_con_mode 
- #1356 Apply elapsed-time absence decay and stale-gap reset to HUD scope 
- #1351 Eliminate timer race in stalled-body HTB bulk cancellation test 
- #1358 Harden shared runtime JSON and JSONL loaders against invalid UTF-8 and non-finite constant
- #1353 Verify __pycache__ and lab modules in Wi-Fi motion lab trust checks 
- #1352 Use integer microsecond binning and validate finite timestamps in wifi_monitor_probe 
- #1349 Validate wifi_phy_probe CLI storage caps and guard startup cleanup 
- #1347 Validate quiet baseline entries in build_room_profile 
- #1344 fix(presence_heat): remove unary plus on node_id to use covering index 

## 2026.12.30.5 (2026-12-30 16:55 MST)
- #1335 Merge remote-tracking branch 'origin/main' into stitch/add-bounded-file-reader-runtime-jm0
- #1329 Merge remote-tracking branch 'origin/main' into stitch/deck-canvas-keyboard-nav-aria-jm0-7
- #1328 Merge remote-tracking branch 'origin/main' into stitch/gate-map-brightness-on-candim-jm1-4

## 2026.12.30.4 (2026-12-30 16:16 MST)
- #1342 Wrap Band Waterfall readout and add touch and keyboard access 
- #1341 Add dialog ARIA semantics and ES5 Tab focus trap to Apartment Map #sheet 
- #1332 Merge branch 'main' into stitch/wrap-signal-lab-heading-metadata-jm1-5b43e22f-6087-4e14-bc

## 2026.12.30.3 (2026-12-30 15:38 MST)
- #1333 Refresh open contact drawer on /api/meta HTTP 304 

## 2026.12.30.2 (2026-12-30 14:59 MST)
- #1337 Add shared safe file readers in lab runtime and harden mainline_probe I/O 
- #1334 Enforce zero-mock Wi-Fi frequency gating and 2485 MHz band alignment 
- #1293 Merge branch 'main' into stitch/fx-7d-presence-and-interactive-waterfall-jm0-cee9396c-c3c3
- #1277 Merge remote-tracking branch 'origin/main' into stitch/fix-auth-overlay-scroll-wrap-scalin
- #1268 Merge remote-tracking branch 'origin/main' into stitch/stream-copy-tamper-fixtures-jm1-1ee
- #1327 Fix test_map_header_reflow static guard anchors in amap_es56.js and map_es56.html 
- #1325 Merge branch 'main' into stitch/modal-overlay-dialog-a11y-jm1-b4765b8a-427d-4777-947e-b3fc
- #1323 Add bounded WebSocket handshake timeout with fallback recovery 
- #1321 Merge remote-tracking branch 'origin/main' into stitch/relax-edit-tray-min-height-short-vi
- #1320 Merge remote-tracking branch 'origin/main' into stitch/add-guarded-wav-io-helpers-jm1-99ff
- #1319 fix(amap): wrap long names and lamp slugs in #sheet bottom sheet 
- #1318 Add shared occupancy state validator in rfmap model 
- #1317 Validate rfmap CLI and runtime boundaries with shared helpers 
- #1316 Merge remote-tracking branch 'origin/main' into stitch/wrap-command-receipt-action-names-j
- #1315 Guard trace, trace_pipe, and enable file I/O in vault_sentinel 
- #1314 fix(lab): distinguish missing and invalid soak reports in evaluate_soak_gate 
- #1313 Validate BSSID baseline and perturbation fields in is_room_calibrated 
- #1312 Adopt shared deck.lab.validation helpers across RTL-SDR modules 
- #1311 Merge remote-tracking branch 'origin/main' into stitch/fix-paint-entity-merge-lights-tray-
- #1310 Add Chrome 56-safe word breaking to Shift Report (#repB) 
- #1309 Harden chronometer RTC and /proc capability probes 
- #1308 Validate duration_s and max_frames before toggling prima con_mode 
- #1307 Validate detector, sampler, daemon, and CLI numeric parameters in wifi_motion_lab 
- #1306 Guard wifi_motion_lab summary readers and enforce strict JSON 
- #1305 Harden Wi-Fi lab launcher trust checks and mksh mode parsing 
- #1304 Harden wifi_phy_probe liveness, scan parsing, and CLI bounds 
- #1303 Gate stale magnetometer headings during standby in rf_room_map 
- #1301 Anchor boot canvas callouts inside header reserve 
- #1300 Skip unchanged portrait reload and show muted SLEEP status in Operator Rig 
- #1297 Guard auth input and boot keydown handlers against unintended splash teardown 
- #1296 Merge remote-tracking branch 'origin/main' into stitch/snapshot-etag-cache-es5-304-polling
- #1295 fix(hud): clear pinned lock when overflow ends and gate focus on plottability 
- #1294 Normalize rssi_hist keys in fleet_ingest and lowercase atlas lookups 
- #1292 Guard frontend localStorage calls with ES5 helpers 
- #1291 Merge remote-tracking branch 'origin/main' into stitch/amap-lamp-label-collision-avoidance
- #1290 Wrap Presence contact labels and add ledger tooltips and drawer access 
- #1289 Seed initial lamp state and enforce reduced-motion guards 
- #1288 Fix test_contact_drawer_state EYE harness extraction and recency fixture 
- #1286 Add Chrome 56 ES5 ETag and HTTP 304 caching to loadField() 
- #1285 Wire drawFx2 into renderFx with Time Machine clock support 
- #1284 Fix map auth overlay reflow and button text scaling 
- #1283 Fix portrait #field aspect ratio shrinkage on rotation 
- #1282 Filter and redraw contact drawer chart during Time Machine replay 
- #1281 Harden file readers in sensor probe verifier 
- #1278 Preserve full LTE streak key on Spectrum Field click 
- #1271 fix(ui): inherit integer line-height on mobile #sub to avoid fractional hudScopeC offset 
- #1280 Rebalance edit tray flex budget and mobile sidebar height 
- #1276 Wrap live tray lamp names and sync native title tooltips 
- #1275 fix(wifi_phy_probe): validate SIGNAL_POLL dBm and link fields 
- #1274 Add early exit and ascending probe to LTE cells scan 
- #1272 Add Chrome 56-safe word wrapping to .kv .k keys 

## 2026.12.30.1 (2026-12-30 12:51 MST)
- #1293 Merge branch 'main' into stitch/fx-7d-presence-and-interactive-waterfall-jm0-cee9396c-c3c3
- #1277 Merge remote-tracking branch 'origin/main' into stitch/fix-auth-overlay-scroll-wrap-scalin
- #1268 Merge remote-tracking branch 'origin/main' into stitch/stream-copy-tamper-fixtures-jm1-1ee
- #1327 Fix test_map_header_reflow static guard anchors in amap_es56.js and map_es56.html 
- #1325 Merge branch 'main' into stitch/modal-overlay-dialog-a11y-jm1-b4765b8a-427d-4777-947e-b3fc
- #1323 Add bounded WebSocket handshake timeout with fallback recovery 
- #1321 Merge remote-tracking branch 'origin/main' into stitch/relax-edit-tray-min-height-short-vi
- #1320 Merge remote-tracking branch 'origin/main' into stitch/add-guarded-wav-io-helpers-jm1-99ff
- #1319 fix(amap): wrap long names and lamp slugs in #sheet bottom sheet 
- #1318 Add shared occupancy state validator in rfmap model 
- #1317 Validate rfmap CLI and runtime boundaries with shared helpers 
- #1316 Merge remote-tracking branch 'origin/main' into stitch/wrap-command-receipt-action-names-j
- #1315 Guard trace, trace_pipe, and enable file I/O in vault_sentinel 
- #1314 fix(lab): distinguish missing and invalid soak reports in evaluate_soak_gate 
- #1313 Validate BSSID baseline and perturbation fields in is_room_calibrated 
- #1312 Adopt shared deck.lab.validation helpers across RTL-SDR modules 
- #1311 Merge remote-tracking branch 'origin/main' into stitch/fix-paint-entity-merge-lights-tray-
- #1310 Add Chrome 56-safe word breaking to Shift Report (#repB) 
- #1309 Harden chronometer RTC and /proc capability probes 
- #1308 Validate duration_s and max_frames before toggling prima con_mode 
- #1307 Validate detector, sampler, daemon, and CLI numeric parameters in wifi_motion_lab 
- #1306 Guard wifi_motion_lab summary readers and enforce strict JSON 
- #1305 Harden Wi-Fi lab launcher trust checks and mksh mode parsing 
- #1304 Harden wifi_phy_probe liveness, scan parsing, and CLI bounds 
- #1303 Gate stale magnetometer headings during standby in rf_room_map 
- #1301 Anchor boot canvas callouts inside header reserve 
- #1300 Skip unchanged portrait reload and show muted SLEEP status in Operator Rig 
- #1297 Guard auth input and boot keydown handlers against unintended splash teardown 
- #1296 Merge remote-tracking branch 'origin/main' into stitch/snapshot-etag-cache-es5-304-polling
- #1295 fix(hud): clear pinned lock when overflow ends and gate focus on plottability 
- #1294 Normalize rssi_hist keys in fleet_ingest and lowercase atlas lookups 
- #1292 Guard frontend localStorage calls with ES5 helpers 
- #1291 Merge remote-tracking branch 'origin/main' into stitch/amap-lamp-label-collision-avoidance
- #1290 Wrap Presence contact labels and add ledger tooltips and drawer access 
- #1289 Seed initial lamp state and enforce reduced-motion guards 
- #1288 Fix test_contact_drawer_state EYE harness extraction and recency fixture 
- #1286 Add Chrome 56 ES5 ETag and HTTP 304 caching to loadField() 
- #1285 Wire drawFx2 into renderFx with Time Machine clock support 
- #1284 Fix map auth overlay reflow and button text scaling 
- #1283 Fix portrait #field aspect ratio shrinkage on rotation 
- #1282 Filter and redraw contact drawer chart during Time Machine replay 
- #1281 Harden file readers in sensor probe verifier 
- #1278 Preserve full LTE streak key on Spectrum Field click 
- #1271 fix(ui): inherit integer line-height on mobile #sub to avoid fractional hudScopeC offset 
- #1280 Rebalance edit tray flex budget and mobile sidebar height 
- #1276 Wrap live tray lamp names and sync native title tooltips 
- #1275 fix(wifi_phy_probe): validate SIGNAL_POLL dBm and link fields 
- #1274 Add early exit and ascending probe to LTE cells scan 
- #1272 Add Chrome 56-safe word wrapping to .kv .k keys 

## 2026.12.30.1 (2026-12-30 11:34 MST)
- #1318 Add shared occupancy state validator in rfmap model 
- #1317 Validate rfmap CLI and runtime boundaries with shared helpers 
- #1316 Merge remote-tracking branch 'origin/main' into stitch/wrap-command-receipt-action-names-j
- #1315 Guard trace, trace_pipe, and enable file I/O in vault_sentinel 
- #1314 fix(lab): distinguish missing and invalid soak reports in evaluate_soak_gate 
- #1313 Validate BSSID baseline and perturbation fields in is_room_calibrated 
- #1312 Adopt shared deck.lab.validation helpers across RTL-SDR modules 
- #1311 Merge remote-tracking branch 'origin/main' into stitch/fix-paint-entity-merge-lights-tray-
- #1310 Add Chrome 56-safe word breaking to Shift Report (#repB) 
- #1309 Harden chronometer RTC and /proc capability probes 
- #1308 Validate duration_s and max_frames before toggling prima con_mode 
- #1307 Validate detector, sampler, daemon, and CLI numeric parameters in wifi_motion_lab 
- #1306 Guard wifi_motion_lab summary readers and enforce strict JSON 
- #1305 Harden Wi-Fi lab launcher trust checks and mksh mode parsing 
- #1304 Harden wifi_phy_probe liveness, scan parsing, and CLI bounds 
- #1303 Gate stale magnetometer headings during standby in rf_room_map 
- #1301 Anchor boot canvas callouts inside header reserve 
- #1300 Skip unchanged portrait reload and show muted SLEEP status in Operator Rig 
- #1297 Guard auth input and boot keydown handlers against unintended splash teardown 
- #1296 Merge remote-tracking branch 'origin/main' into stitch/snapshot-etag-cache-es5-304-polling
- #1295 fix(hud): clear pinned lock when overflow ends and gate focus on plottability 
- #1294 Normalize rssi_hist keys in fleet_ingest and lowercase atlas lookups 
- #1292 Guard frontend localStorage calls with ES5 helpers 
- #1291 Merge remote-tracking branch 'origin/main' into stitch/amap-lamp-label-collision-avoidance
- #1290 Wrap Presence contact labels and add ledger tooltips and drawer access 
- #1289 Seed initial lamp state and enforce reduced-motion guards 
- #1288 Fix test_contact_drawer_state EYE harness extraction and recency fixture 
- #1286 Add Chrome 56 ES5 ETag and HTTP 304 caching to loadField() 
- #1285 Wire drawFx2 into renderFx with Time Machine clock support 
- #1284 Fix map auth overlay reflow and button text scaling 
- #1283 Fix portrait #field aspect ratio shrinkage on rotation 
- #1282 Filter and redraw contact drawer chart during Time Machine replay 
- #1281 Harden file readers in sensor probe verifier 
- #1278 Preserve full LTE streak key on Spectrum Field click 
- #1271 fix(ui): inherit integer line-height on mobile #sub to avoid fractional hudScopeC offset 
- #1280 Rebalance edit tray flex budget and mobile sidebar height 
- #1276 Wrap live tray lamp names and sync native title tooltips 
- #1275 fix(wifi_phy_probe): validate SIGNAL_POLL dBm and link fields 
- #1274 Add early exit and ascending probe to LTE cells scan 
- #1272 Add Chrome 56-safe word wrapping to .kv .k keys 

## 2026.12.30.1 (2026-12-30 10:55 MST)
- #1308 Validate duration_s and max_frames before toggling prima con_mode 
- #1307 Validate detector, sampler, daemon, and CLI numeric parameters in wifi_motion_lab 
- #1306 Guard wifi_motion_lab summary readers and enforce strict JSON 
- #1305 Harden Wi-Fi lab launcher trust checks and mksh mode parsing 
- #1304 Harden wifi_phy_probe liveness, scan parsing, and CLI bounds 
- #1303 Gate stale magnetometer headings during standby in rf_room_map 
- #1301 Anchor boot canvas callouts inside header reserve 
- #1300 Skip unchanged portrait reload and show muted SLEEP status in Operator Rig 
- #1297 Guard auth input and boot keydown handlers against unintended splash teardown 
- #1296 Merge remote-tracking branch 'origin/main' into stitch/snapshot-etag-cache-es5-304-polling
- #1295 fix(hud): clear pinned lock when overflow ends and gate focus on plottability 
- #1294 Normalize rssi_hist keys in fleet_ingest and lowercase atlas lookups 
- #1292 Guard frontend localStorage calls with ES5 helpers 
- #1291 Merge remote-tracking branch 'origin/main' into stitch/amap-lamp-label-collision-avoidance
- #1290 Wrap Presence contact labels and add ledger tooltips and drawer access 
- #1289 Seed initial lamp state and enforce reduced-motion guards 
- #1288 Fix test_contact_drawer_state EYE harness extraction and recency fixture 
- #1286 Add Chrome 56 ES5 ETag and HTTP 304 caching to loadField() 
- #1285 Wire drawFx2 into renderFx with Time Machine clock support 
- #1284 Fix map auth overlay reflow and button text scaling 
- #1283 Fix portrait #field aspect ratio shrinkage on rotation 
- #1282 Filter and redraw contact drawer chart during Time Machine replay 
- #1281 Harden file readers in sensor probe verifier 
- #1278 Preserve full LTE streak key on Spectrum Field click 
- #1271 fix(ui): inherit integer line-height on mobile #sub to avoid fractional hudScopeC offset 
- #1280 Rebalance edit tray flex budget and mobile sidebar height 
- #1276 Wrap live tray lamp names and sync native title tooltips 
- #1275 fix(wifi_phy_probe): validate SIGNAL_POLL dBm and link fields 
- #1274 Add early exit and ascending probe to LTE cells scan 
- #1272 Add Chrome 56-safe word wrapping to .kv .k keys 

## 2026.12.30.1 (2026-12-30 09:40 MST)
- #1288 Fix test_contact_drawer_state EYE harness extraction and recency fixture 
- #1286 Add Chrome 56 ES5 ETag and HTTP 304 caching to loadField() 
- #1285 Wire drawFx2 into renderFx with Time Machine clock support 
- #1284 Fix map auth overlay reflow and button text scaling 
- #1283 Fix portrait #field aspect ratio shrinkage on rotation 
- #1282 Filter and redraw contact drawer chart during Time Machine replay 
- #1281 Harden file readers in sensor probe verifier 
- #1278 Preserve full LTE streak key on Spectrum Field click 
- #1271 fix(ui): inherit integer line-height on mobile #sub to avoid fractional hudScopeC offset 
- #1280 Rebalance edit tray flex budget and mobile sidebar height 
- #1276 Wrap live tray lamp names and sync native title tooltips 
- #1275 fix(wifi_phy_probe): validate SIGNAL_POLL dBm and link fields 
- #1274 Add early exit and ascending probe to LTE cells scan 
- #1272 Add Chrome 56-safe word wrapping to .kv .k keys 

## 2026.12.30.1 (2026-12-30 08:22 MST)
- #1280 Rebalance edit tray flex budget and mobile sidebar height 
- #1276 Wrap live tray lamp names and sync native title tooltips 
- #1275 fix(wifi_phy_probe): validate SIGNAL_POLL dBm and link fields 
- #1274 Add early exit and ascending probe to LTE cells scan 
- #1272 Add Chrome 56-safe word wrapping to .kv .k keys 

## 2026.12.30.1 (2026-12-30 07:45 MST)
- (no PR merges in this window)

## 2026.12.30.1 (2026-12-30 06:32 MST)
- (no PR merges in this window)

## 2026.12.30.1 (2026-12-30 05:46 MST)
- (no PR merges in this window)

## 2026.12.30.1 (2026-12-30 05:05 MST)
- (no PR merges in this window)

## 2026.12.30.1 (2026-12-30 03:46 MST)
- (no PR merges in this window)

## 2026.12.30.1 (2026-12-30 03:00 MST)
- (no PR merges in this window)

## 2026.12.30.1 (2026-12-30 02:22 MST)
- (no PR merges in this window)

## 2026.12.30.1 (2026-12-30 01:36 MST)
- (no PR merges in this window)

## 2026.12.30.1 (2026-12-30 00:54 MST)
- #1266 Harden SQLite pruner parameter validation and symlink guards 
- #1263 Harden wifi_motion_lab_ctl.sh module trust checks and directory normalization 
- #1253 Prefer exact interface match before wlan* fallback in read_proc_wireless 
- #1261 Harden chronometer telemetry readers with bounded non-following I/O 
- #1259 Validate RF room map CLI and runtime numeric parameters 
- #1258 rfmap: evict weak BSSIDs deterministically and raise tracked cap to 256 
- #1256 Harden prima_con_mode.py with regular-file and O_NONBLOCK checks 
- #1255 Delegate optical probe I/O to runtime helpers and harden storage check 
- #1254 fix(rfmap): track pending PID spawns and exits across soak samples 
- #1250 Preserve EARFCN and scan 24h LTE cells in /api/contact 
- #1247 Reject symlinks and bound capture reads in RTL-SDR Gate 2 
- #1246 Order field_bundle Wi-Fi metadata by latest timestamp 
- #1245 Aggregate earliest first-seen across fleet Wi-Fi queries and contact lookup 
- #1244 vault_sentinel: deduplicate segments by device/inode and harden non-regular file handling 
- #1243 Harden sensor_probe verify.py with deck.lab.validation helpers 
- #1242 Fix inspect_dev_bus_usb permission accounting to fail closed 
- #1241 Harden Vault Sentinel Gate 1 and Gate 3 validation 
- #1240 Validate finite floats in optical probe witness, correlator, and metrics 
- #1230 Merge remote-tracking branch 'origin/main' into stitch/validate-finite-poll-hz-and-timesta
- #1222 Merge remote-tracking branch 'origin/main' into stitch/guard-early-return-jsonl-writes-jm0
- #1239 Use flex truncation in HUD Contacts identity cell 
- #1238 Anchor lamp sheet to viewport on tablet and short-height screens 
- #1237 Scale AMap edit sidebar with rem width and wrap lamp labels 
- #1236 Harden runtime lock and reader helpers with non-blocking fd checks 
- #1235 Enforce upstream status gating in read_sensor_orientation_adapter 
- #1234 Remove mobile max-height cap on contacts card (#conWrap) 
- #1233 rfmap: unify calibration floorplan resolution across Gate 2 and scorer 
- #1232 Deduplicate ambient BSSIDs in unassociated scan updates 
- #1231 Adopt try_append and event_log health in Wi-Fi daemons 
- #1227 Merge branch 'main' into stitch/fix-wifi-probe-runtime-root-paths-jm0-9e6c05b2-4770-4c16-a
- #1202 Merge branch 'main' into stitch/harden-camera2-helper-luma-json-ipc-jm1-28922ff5-8f28-463d
- #1229 Centralize strict numeric and boolean gate validators in deck/lab/gates.py 
- #1228 Validate ultrasonic modem DSP parameters and harden sweep report reads 
- #1226 fix(rtl_sdr): fail closed on missing or unreadable /dev/bus/usb 
- #1225 Fix radiotap namespace word index tracking across extended present words 
- #1224 Add shared numeric validation module for sensor_probe 
- #1223 Add non-fatal RotatingJsonlWriter.try_append for RFMap daemons 
- #1221 rfmap: fail closed on untagged room profiles when expected geometry is provided 
- #1219 Harden vault sentinel and chronometer file I/O helpers 
- #1218 vault_sentinel: reject duplicate segment filenames and path aliases 
- #1217 fix(wifi_phy_probe): validate HT secondary offset and merge wider VHT widths 
- #1212 Allow atomic report temp os.open in modem_ctrl_probe Stage 1 test 
- #1210 Merge remote-tracking branch 'origin/main' into stitch/fix-overflow-unpin-wrap-waterfall-f

## 2026.12.29.2 (2026-12-29 23:31 MST)
- #1266 Harden SQLite pruner parameter validation and symlink guards 
- #1263 Harden wifi_motion_lab_ctl.sh module trust checks and directory normalization 
- #1253 Prefer exact interface match before wlan* fallback in read_proc_wireless 
- #1261 Harden chronometer telemetry readers with bounded non-following I/O 
- #1259 Validate RF room map CLI and runtime numeric parameters 
- #1258 rfmap: evict weak BSSIDs deterministically and raise tracked cap to 256 
- #1256 Harden prima_con_mode.py with regular-file and O_NONBLOCK checks 
- #1255 Delegate optical probe I/O to runtime helpers and harden storage check 
- #1254 fix(rfmap): track pending PID spawns and exits across soak samples 
- #1250 Preserve EARFCN and scan 24h LTE cells in /api/contact 
- #1247 Reject symlinks and bound capture reads in RTL-SDR Gate 2 
- #1246 Order field_bundle Wi-Fi metadata by latest timestamp 
- #1245 Aggregate earliest first-seen across fleet Wi-Fi queries and contact lookup 
- #1244 vault_sentinel: deduplicate segments by device/inode and harden non-regular file handling 
- #1243 Harden sensor_probe verify.py with deck.lab.validation helpers 
- #1242 Fix inspect_dev_bus_usb permission accounting to fail closed 
- #1241 Harden Vault Sentinel Gate 1 and Gate 3 validation 
- #1240 Validate finite floats in optical probe witness, correlator, and metrics 
- #1230 Merge remote-tracking branch 'origin/main' into stitch/validate-finite-poll-hz-and-timesta
- #1222 Merge remote-tracking branch 'origin/main' into stitch/guard-early-return-jsonl-writes-jm0
- #1239 Use flex truncation in HUD Contacts identity cell 
- #1238 Anchor lamp sheet to viewport on tablet and short-height screens 
- #1237 Scale AMap edit sidebar with rem width and wrap lamp labels 
- #1236 Harden runtime lock and reader helpers with non-blocking fd checks 
- #1235 Enforce upstream status gating in read_sensor_orientation_adapter 
- #1234 Remove mobile max-height cap on contacts card (#conWrap) 
- #1233 rfmap: unify calibration floorplan resolution across Gate 2 and scorer 
- #1232 Deduplicate ambient BSSIDs in unassociated scan updates 
- #1231 Adopt try_append and event_log health in Wi-Fi daemons 
- #1227 Merge branch 'main' into stitch/fix-wifi-probe-runtime-root-paths-jm0-9e6c05b2-4770-4c16-a
- #1202 Merge branch 'main' into stitch/harden-camera2-helper-luma-json-ipc-jm1-28922ff5-8f28-463d
- #1229 Centralize strict numeric and boolean gate validators in deck/lab/gates.py 
- #1228 Validate ultrasonic modem DSP parameters and harden sweep report reads 
- #1226 fix(rtl_sdr): fail closed on missing or unreadable /dev/bus/usb 
- #1225 Fix radiotap namespace word index tracking across extended present words 
- #1224 Add shared numeric validation module for sensor_probe 
- #1223 Add non-fatal RotatingJsonlWriter.try_append for RFMap daemons 
- #1221 rfmap: fail closed on untagged room profiles when expected geometry is provided 
- #1219 Harden vault sentinel and chronometer file I/O helpers 
- #1218 vault_sentinel: reject duplicate segment filenames and path aliases 
- #1217 fix(wifi_phy_probe): validate HT secondary offset and merge wider VHT widths 
- #1212 Allow atomic report temp os.open in modem_ctrl_probe Stage 1 test 
- #1210 Merge remote-tracking branch 'origin/main' into stitch/fix-overflow-unpin-wrap-waterfall-f

## 2026.12.29.2 (2026-12-29 22:50 MST)
- #1266 Harden SQLite pruner parameter validation and symlink guards 
- #1263 Harden wifi_motion_lab_ctl.sh module trust checks and directory normalization 
- #1253 Prefer exact interface match before wlan* fallback in read_proc_wireless 
- #1261 Harden chronometer telemetry readers with bounded non-following I/O 
- #1259 Validate RF room map CLI and runtime numeric parameters 
- #1258 rfmap: evict weak BSSIDs deterministically and raise tracked cap to 256 
- #1256 Harden prima_con_mode.py with regular-file and O_NONBLOCK checks 
- #1255 Delegate optical probe I/O to runtime helpers and harden storage check 
- #1254 fix(rfmap): track pending PID spawns and exits across soak samples 
- #1250 Preserve EARFCN and scan 24h LTE cells in /api/contact 
- #1247 Reject symlinks and bound capture reads in RTL-SDR Gate 2 
- #1246 Order field_bundle Wi-Fi metadata by latest timestamp 
- #1245 Aggregate earliest first-seen across fleet Wi-Fi queries and contact lookup 
- #1244 vault_sentinel: deduplicate segments by device/inode and harden non-regular file handling 
- #1243 Harden sensor_probe verify.py with deck.lab.validation helpers 
- #1242 Fix inspect_dev_bus_usb permission accounting to fail closed 
- #1241 Harden Vault Sentinel Gate 1 and Gate 3 validation 
- #1240 Validate finite floats in optical probe witness, correlator, and metrics 
- #1230 Merge remote-tracking branch 'origin/main' into stitch/validate-finite-poll-hz-and-timesta
- #1222 Merge remote-tracking branch 'origin/main' into stitch/guard-early-return-jsonl-writes-jm0
- #1239 Use flex truncation in HUD Contacts identity cell 
- #1238 Anchor lamp sheet to viewport on tablet and short-height screens 
- #1237 Scale AMap edit sidebar with rem width and wrap lamp labels 
- #1236 Harden runtime lock and reader helpers with non-blocking fd checks 
- #1235 Enforce upstream status gating in read_sensor_orientation_adapter 
- #1234 Remove mobile max-height cap on contacts card (#conWrap) 
- #1233 rfmap: unify calibration floorplan resolution across Gate 2 and scorer 
- #1232 Deduplicate ambient BSSIDs in unassociated scan updates 
- #1231 Adopt try_append and event_log health in Wi-Fi daemons 
- #1227 Merge branch 'main' into stitch/fix-wifi-probe-runtime-root-paths-jm0-9e6c05b2-4770-4c16-a
- #1202 Merge branch 'main' into stitch/harden-camera2-helper-luma-json-ipc-jm1-28922ff5-8f28-463d
- #1229 Centralize strict numeric and boolean gate validators in deck/lab/gates.py 
- #1228 Validate ultrasonic modem DSP parameters and harden sweep report reads 
- #1226 fix(rtl_sdr): fail closed on missing or unreadable /dev/bus/usb 
- #1225 Fix radiotap namespace word index tracking across extended present words 
- #1224 Add shared numeric validation module for sensor_probe 
- #1223 Add non-fatal RotatingJsonlWriter.try_append for RFMap daemons 
- #1221 rfmap: fail closed on untagged room profiles when expected geometry is provided 
- #1219 Harden vault sentinel and chronometer file I/O helpers 
- #1218 vault_sentinel: reject duplicate segment filenames and path aliases 
- #1217 fix(wifi_phy_probe): validate HT secondary offset and merge wider VHT widths 
- #1212 Allow atomic report temp os.open in modem_ctrl_probe Stage 1 test 
- #1210 Merge remote-tracking branch 'origin/main' into stitch/fix-overflow-unpin-wrap-waterfall-f

## 2026.12.29.2 (2026-12-29 22:11 MST)
- #1266 Harden SQLite pruner parameter validation and symlink guards 
- #1263 Harden wifi_motion_lab_ctl.sh module trust checks and directory normalization 
- #1253 Prefer exact interface match before wlan* fallback in read_proc_wireless 
- #1261 Harden chronometer telemetry readers with bounded non-following I/O 
- #1259 Validate RF room map CLI and runtime numeric parameters 
- #1258 rfmap: evict weak BSSIDs deterministically and raise tracked cap to 256 
- #1256 Harden prima_con_mode.py with regular-file and O_NONBLOCK checks 
- #1255 Delegate optical probe I/O to runtime helpers and harden storage check 
- #1254 fix(rfmap): track pending PID spawns and exits across soak samples 
- #1250 Preserve EARFCN and scan 24h LTE cells in /api/contact 
- #1247 Reject symlinks and bound capture reads in RTL-SDR Gate 2 
- #1246 Order field_bundle Wi-Fi metadata by latest timestamp 
- #1245 Aggregate earliest first-seen across fleet Wi-Fi queries and contact lookup 
- #1244 vault_sentinel: deduplicate segments by device/inode and harden non-regular file handling 
- #1243 Harden sensor_probe verify.py with deck.lab.validation helpers 
- #1242 Fix inspect_dev_bus_usb permission accounting to fail closed 
- #1241 Harden Vault Sentinel Gate 1 and Gate 3 validation 
- #1240 Validate finite floats in optical probe witness, correlator, and metrics 
- #1230 Merge remote-tracking branch 'origin/main' into stitch/validate-finite-poll-hz-and-timesta
- #1222 Merge remote-tracking branch 'origin/main' into stitch/guard-early-return-jsonl-writes-jm0
- #1239 Use flex truncation in HUD Contacts identity cell 
- #1238 Anchor lamp sheet to viewport on tablet and short-height screens 
- #1237 Scale AMap edit sidebar with rem width and wrap lamp labels 
- #1236 Harden runtime lock and reader helpers with non-blocking fd checks 
- #1235 Enforce upstream status gating in read_sensor_orientation_adapter 
- #1234 Remove mobile max-height cap on contacts card (#conWrap) 
- #1233 rfmap: unify calibration floorplan resolution across Gate 2 and scorer 
- #1232 Deduplicate ambient BSSIDs in unassociated scan updates 
- #1231 Adopt try_append and event_log health in Wi-Fi daemons 
- #1227 Merge branch 'main' into stitch/fix-wifi-probe-runtime-root-paths-jm0-9e6c05b2-4770-4c16-a
- #1202 Merge branch 'main' into stitch/harden-camera2-helper-luma-json-ipc-jm1-28922ff5-8f28-463d
- #1229 Centralize strict numeric and boolean gate validators in deck/lab/gates.py 
- #1228 Validate ultrasonic modem DSP parameters and harden sweep report reads 
- #1226 fix(rtl_sdr): fail closed on missing or unreadable /dev/bus/usb 
- #1225 Fix radiotap namespace word index tracking across extended present words 
- #1224 Add shared numeric validation module for sensor_probe 
- #1223 Add non-fatal RotatingJsonlWriter.try_append for RFMap daemons 
- #1221 rfmap: fail closed on untagged room profiles when expected geometry is provided 
- #1219 Harden vault sentinel and chronometer file I/O helpers 
- #1218 vault_sentinel: reject duplicate segment filenames and path aliases 
- #1217 fix(wifi_phy_probe): validate HT secondary offset and merge wider VHT widths 
- #1212 Allow atomic report temp os.open in modem_ctrl_probe Stage 1 test 
- #1210 Merge remote-tracking branch 'origin/main' into stitch/fix-overflow-unpin-wrap-waterfall-f

## 2026.12.29.2 (2026-12-29 12:35 MST)
- #1230 Merge remote-tracking branch 'origin/main' into stitch/validate-finite-poll-hz-and-timesta
- #1222 Merge remote-tracking branch 'origin/main' into stitch/guard-early-return-jsonl-writes-jm0
- #1239 Use flex truncation in HUD Contacts identity cell 
- #1238 Anchor lamp sheet to viewport on tablet and short-height screens 
- #1237 Scale AMap edit sidebar with rem width and wrap lamp labels 
- #1236 Harden runtime lock and reader helpers with non-blocking fd checks 
- #1235 Enforce upstream status gating in read_sensor_orientation_adapter 
- #1234 Remove mobile max-height cap on contacts card (#conWrap) 
- #1233 rfmap: unify calibration floorplan resolution across Gate 2 and scorer 
- #1232 Deduplicate ambient BSSIDs in unassociated scan updates 
- #1231 Adopt try_append and event_log health in Wi-Fi daemons 
- #1227 Merge branch 'main' into stitch/fix-wifi-probe-runtime-root-paths-jm0-9e6c05b2-4770-4c16-a
- #1202 Merge branch 'main' into stitch/harden-camera2-helper-luma-json-ipc-jm1-28922ff5-8f28-463d
- #1229 Centralize strict numeric and boolean gate validators in deck/lab/gates.py 
- #1228 Validate ultrasonic modem DSP parameters and harden sweep report reads 
- #1226 fix(rtl_sdr): fail closed on missing or unreadable /dev/bus/usb 
- #1225 Fix radiotap namespace word index tracking across extended present words 
- #1224 Add shared numeric validation module for sensor_probe 
- #1223 Add non-fatal RotatingJsonlWriter.try_append for RFMap daemons 
- #1221 rfmap: fail closed on untagged room profiles when expected geometry is provided 
- #1219 Harden vault sentinel and chronometer file I/O helpers 
- #1218 vault_sentinel: reject duplicate segment filenames and path aliases 
- #1217 fix(wifi_phy_probe): validate HT secondary offset and merge wider VHT widths 
- #1212 Allow atomic report temp os.open in modem_ctrl_probe Stage 1 test 
- #1210 Merge remote-tracking branch 'origin/main' into stitch/fix-overflow-unpin-wrap-waterfall-f

## 2026.12.29.2 (2026-12-29 11:39 MST)
- #1239 Use flex truncation in HUD Contacts identity cell 
- #1238 Anchor lamp sheet to viewport on tablet and short-height screens 
- #1237 Scale AMap edit sidebar with rem width and wrap lamp labels 
- #1236 Harden runtime lock and reader helpers with non-blocking fd checks 
- #1235 Enforce upstream status gating in read_sensor_orientation_adapter 
- #1234 Remove mobile max-height cap on contacts card (#conWrap) 
- #1233 rfmap: unify calibration floorplan resolution across Gate 2 and scorer 
- #1232 Deduplicate ambient BSSIDs in unassociated scan updates 
- #1231 Adopt try_append and event_log health in Wi-Fi daemons 
- #1227 Merge branch 'main' into stitch/fix-wifi-probe-runtime-root-paths-jm0-9e6c05b2-4770-4c16-a
- #1202 Merge branch 'main' into stitch/harden-camera2-helper-luma-json-ipc-jm1-28922ff5-8f28-463d
- #1229 Centralize strict numeric and boolean gate validators in deck/lab/gates.py 
- #1228 Validate ultrasonic modem DSP parameters and harden sweep report reads 
- #1226 fix(rtl_sdr): fail closed on missing or unreadable /dev/bus/usb 
- #1225 Fix radiotap namespace word index tracking across extended present words 
- #1224 Add shared numeric validation module for sensor_probe 
- #1223 Add non-fatal RotatingJsonlWriter.try_append for RFMap daemons 
- #1221 rfmap: fail closed on untagged room profiles when expected geometry is provided 
- #1219 Harden vault sentinel and chronometer file I/O helpers 
- #1218 vault_sentinel: reject duplicate segment filenames and path aliases 
- #1217 fix(wifi_phy_probe): validate HT secondary offset and merge wider VHT widths 
- #1212 Allow atomic report temp os.open in modem_ctrl_probe Stage 1 test 
- #1210 Merge remote-tracking branch 'origin/main' into stitch/fix-overflow-unpin-wrap-waterfall-f

## 2026.12.29.2 (2026-12-29 10:05 MST)
- #1202 Merge branch 'main' into stitch/harden-camera2-helper-luma-json-ipc-jm1-28922ff5-8f28-463d
- #1229 Centralize strict numeric and boolean gate validators in deck/lab/gates.py 
- #1228 Validate ultrasonic modem DSP parameters and harden sweep report reads 
- #1226 fix(rtl_sdr): fail closed on missing or unreadable /dev/bus/usb 
- #1225 Fix radiotap namespace word index tracking across extended present words 
- #1224 Add shared numeric validation module for sensor_probe 
- #1223 Add non-fatal RotatingJsonlWriter.try_append for RFMap daemons 
- #1221 rfmap: fail closed on untagged room profiles when expected geometry is provided 
- #1219 Harden vault sentinel and chronometer file I/O helpers 
- #1218 vault_sentinel: reject duplicate segment filenames and path aliases 
- #1217 fix(wifi_phy_probe): validate HT secondary offset and merge wider VHT widths 
- #1212 Allow atomic report temp os.open in modem_ctrl_probe Stage 1 test 
- #1210 Merge remote-tracking branch 'origin/main' into stitch/fix-overflow-unpin-wrap-waterfall-f

## 2026.12.29.2 (2026-12-29 09:28 MST)
- #1229 Centralize strict numeric and boolean gate validators in deck/lab/gates.py 
- #1228 Validate ultrasonic modem DSP parameters and harden sweep report reads 
- #1226 fix(rtl_sdr): fail closed on missing or unreadable /dev/bus/usb 
- #1225 Fix radiotap namespace word index tracking across extended present words 
- #1224 Add shared numeric validation module for sensor_probe 
- #1223 Add non-fatal RotatingJsonlWriter.try_append for RFMap daemons 
- #1221 rfmap: fail closed on untagged room profiles when expected geometry is provided 
- #1219 Harden vault sentinel and chronometer file I/O helpers 
- #1218 vault_sentinel: reject duplicate segment filenames and path aliases 
- #1217 fix(wifi_phy_probe): validate HT secondary offset and merge wider VHT widths 
- #1212 Allow atomic report temp os.open in modem_ctrl_probe Stage 1 test 
- #1210 Merge remote-tracking branch 'origin/main' into stitch/fix-overflow-unpin-wrap-waterfall-f

## 2026.12.29.2 (2026-12-29 07:58 MST)
- #1212 Allow atomic report temp os.open in modem_ctrl_probe Stage 1 test 
- #1210 Merge remote-tracking branch 'origin/main' into stitch/fix-overflow-unpin-wrap-waterfall-f

## 2026.12.29.2 (2026-12-29 07:22 MST)
- #1212 Allow atomic report temp os.open in modem_ctrl_probe Stage 1 test 
- #1210 Merge remote-tracking branch 'origin/main' into stitch/fix-overflow-unpin-wrap-waterfall-f

## 2026.12.29.2 (2026-12-29 06:11 MST)
- #1212 Allow atomic report temp os.open in modem_ctrl_probe Stage 1 test 
- #1210 Merge remote-tracking branch 'origin/main' into stitch/fix-overflow-unpin-wrap-waterfall-f

## 2026.12.29.2 (2026-12-29 05:35 MST)
- #1214 Centralize symlink-safe JSONL appends in deck/lab/runtime.py 
- #1213 Harden sensor bridge service export, snapshot permissions, and docs 
- #1211 Fix HUD overflow pill cycling, hover clear on pill entry, and pinned waterfall highlight 
- #1209 Enforce HMAC-only tamper check and Gate 1 eviction key trust 
- #1208 ultrasonic_modem: reject non-finite and boolean carriers and PCM16 samples 
- #1207 Refresh /api/field synchronously when If-None-Match matches a stale snapshot 
- #1206 Deduplicate fleet Wi-Fi queries with node provenance and atlas node_id filter 
- #1205 Add 1800s staleness cutoff to tmPhyAt in Time Machine HUD 

## 2026.12.29.1 (2026-12-29 00:20 MST)
- #1201 Merge remote-tracking branch 'origin/main' into stitch/amap-slider-labels-flex-wrap-jm1-d2
- #1204 Merge branch 'main' into stitch/wrap-hud-scope-legend-items-jm0-6840b3da-a876-47ec-8464-ed
- #1203 rfmap: invalidate room profiles on floorplan geometry change 
- #1200 Wrap fingerprint SSIDs and scale card widths with rem 
- #1199 Validate IIO floats and harden LabFusionDaemon teardown 
- #1198 Walk extended present words and namespace switches in parse_radiotap_header 
- #1196 Wrap Forensics export bundle headers within mobile cards 
- #1195 Gate watchdog_restore behind safety guards and active monitor mode 
- #1193 rfmap: score rooms over shared candidate BSSIDs with 1D cosine guard 
- #1192 Require observed bulk transfer and clean teardown in RTL-SDR probe 
- #1191 Merge remote-tracking branch 'origin/main' into stitch/fail-closed-audio-probe-gate-valida
- #1190 Share noise-floor guards and enforce fail-closed acoustic gates 
- #1189 Verify prior eviction HMAC before signing usb_pull_state.json 
- #1188 Fail closed in Stage 2 ultrasonic sweep report profile loader 
- #1187 Serialize RF calibration updates with LabInstanceLock 
- #1186 Detect MSG_TRUNC and fail closed in WpaSignalClient 
- #1185 Validate optical probe correlator and verifier inputs 
- #1184 Detect Android 11 TLS wireless ADB properties in prima_con_mode.py 
- #1183 fix(prima_monitor_probe): verify per-frame sll_hatype via recvfrom 
- #1182 Harden Camera2BridgeBackend file reads and validate frame dimensions 
- #1181 chronometer: default monotonic clock to CLOCK_MONOTONIC_RAW 
- #1151 Merge branch 'main' into stitch/fix-insights-null-non-numeric-rssi-jm0-fa12bf33-6d9d-4a6b-

## 2026.12.28.5 (2026-12-28 23:40 MST)
- #1201 Merge remote-tracking branch 'origin/main' into stitch/amap-slider-labels-flex-wrap-jm1-d2
- #1204 Merge branch 'main' into stitch/wrap-hud-scope-legend-items-jm0-6840b3da-a876-47ec-8464-ed
- #1203 rfmap: invalidate room profiles on floorplan geometry change 
- #1200 Wrap fingerprint SSIDs and scale card widths with rem 
- #1199 Validate IIO floats and harden LabFusionDaemon teardown 
- #1198 Walk extended present words and namespace switches in parse_radiotap_header 
- #1196 Wrap Forensics export bundle headers within mobile cards 
- #1195 Gate watchdog_restore behind safety guards and active monitor mode 
- #1193 rfmap: score rooms over shared candidate BSSIDs with 1D cosine guard 
- #1192 Require observed bulk transfer and clean teardown in RTL-SDR probe 
- #1191 Merge remote-tracking branch 'origin/main' into stitch/fail-closed-audio-probe-gate-valida
- #1190 Share noise-floor guards and enforce fail-closed acoustic gates 
- #1189 Verify prior eviction HMAC before signing usb_pull_state.json 
- #1188 Fail closed in Stage 2 ultrasonic sweep report profile loader 
- #1187 Serialize RF calibration updates with LabInstanceLock 
- #1186 Detect MSG_TRUNC and fail closed in WpaSignalClient 
- #1185 Validate optical probe correlator and verifier inputs 
- #1184 Detect Android 11 TLS wireless ADB properties in prima_con_mode.py 
- #1183 fix(prima_monitor_probe): verify per-frame sll_hatype via recvfrom 
- #1182 Harden Camera2BridgeBackend file reads and validate frame dimensions 
- #1181 chronometer: default monotonic clock to CLOCK_MONOTONIC_RAW 
- #1151 Merge branch 'main' into stitch/fix-insights-null-non-numeric-rssi-jm0-fa12bf33-6d9d-4a6b-

## 2026.12.28.5 (2026-12-28 23:05 MST)
- #1201 Merge remote-tracking branch 'origin/main' into stitch/amap-slider-labels-flex-wrap-jm1-d2
- #1204 Merge branch 'main' into stitch/wrap-hud-scope-legend-items-jm0-6840b3da-a876-47ec-8464-ed
- #1203 rfmap: invalidate room profiles on floorplan geometry change 
- #1200 Wrap fingerprint SSIDs and scale card widths with rem 
- #1199 Validate IIO floats and harden LabFusionDaemon teardown 
- #1198 Walk extended present words and namespace switches in parse_radiotap_header 
- #1196 Wrap Forensics export bundle headers within mobile cards 
- #1195 Gate watchdog_restore behind safety guards and active monitor mode 
- #1193 rfmap: score rooms over shared candidate BSSIDs with 1D cosine guard 
- #1192 Require observed bulk transfer and clean teardown in RTL-SDR probe 
- #1191 Merge remote-tracking branch 'origin/main' into stitch/fail-closed-audio-probe-gate-valida
- #1190 Share noise-floor guards and enforce fail-closed acoustic gates 
- #1189 Verify prior eviction HMAC before signing usb_pull_state.json 
- #1188 Fail closed in Stage 2 ultrasonic sweep report profile loader 
- #1187 Serialize RF calibration updates with LabInstanceLock 
- #1186 Detect MSG_TRUNC and fail closed in WpaSignalClient 
- #1185 Validate optical probe correlator and verifier inputs 
- #1184 Detect Android 11 TLS wireless ADB properties in prima_con_mode.py 
- #1183 fix(prima_monitor_probe): verify per-frame sll_hatype via recvfrom 
- #1182 Harden Camera2BridgeBackend file reads and validate frame dimensions 
- #1181 chronometer: default monotonic clock to CLOCK_MONOTONIC_RAW 
- #1151 Merge branch 'main' into stitch/fix-insights-null-non-numeric-rssi-jm0-fa12bf33-6d9d-4a6b-

## 2026.12.28.5 (2026-12-28 22:25 MST)
- #1200 Wrap fingerprint SSIDs and scale card widths with rem 
- #1199 Validate IIO floats and harden LabFusionDaemon teardown 
- #1198 Walk extended present words and namespace switches in parse_radiotap_header 
- #1196 Wrap Forensics export bundle headers within mobile cards 
- #1195 Gate watchdog_restore behind safety guards and active monitor mode 
- #1193 rfmap: score rooms over shared candidate BSSIDs with 1D cosine guard 
- #1192 Require observed bulk transfer and clean teardown in RTL-SDR probe 
- #1191 Merge remote-tracking branch 'origin/main' into stitch/fail-closed-audio-probe-gate-valida
- #1190 Share noise-floor guards and enforce fail-closed acoustic gates 
- #1189 Verify prior eviction HMAC before signing usb_pull_state.json 
- #1188 Fail closed in Stage 2 ultrasonic sweep report profile loader 
- #1187 Serialize RF calibration updates with LabInstanceLock 
- #1186 Detect MSG_TRUNC and fail closed in WpaSignalClient 
- #1185 Validate optical probe correlator and verifier inputs 
- #1184 Detect Android 11 TLS wireless ADB properties in prima_con_mode.py 
- #1183 fix(prima_monitor_probe): verify per-frame sll_hatype via recvfrom 
- #1182 Harden Camera2BridgeBackend file reads and validate frame dimensions 
- #1181 chronometer: default monotonic clock to CLOCK_MONOTONIC_RAW 
- #1151 Merge branch 'main' into stitch/fix-insights-null-non-numeric-rssi-jm0-fa12bf33-6d9d-4a6b-

## 2026.12.28.5 (2026-12-28 21:50 MST)
- #1200 Wrap fingerprint SSIDs and scale card widths with rem 
- #1199 Validate IIO floats and harden LabFusionDaemon teardown 
- #1198 Walk extended present words and namespace switches in parse_radiotap_header 
- #1196 Wrap Forensics export bundle headers within mobile cards 
- #1195 Gate watchdog_restore behind safety guards and active monitor mode 
- #1193 rfmap: score rooms over shared candidate BSSIDs with 1D cosine guard 
- #1192 Require observed bulk transfer and clean teardown in RTL-SDR probe 
- #1191 Merge remote-tracking branch 'origin/main' into stitch/fail-closed-audio-probe-gate-valida
- #1190 Share noise-floor guards and enforce fail-closed acoustic gates 
- #1189 Verify prior eviction HMAC before signing usb_pull_state.json 
- #1188 Fail closed in Stage 2 ultrasonic sweep report profile loader 
- #1187 Serialize RF calibration updates with LabInstanceLock 
- #1186 Detect MSG_TRUNC and fail closed in WpaSignalClient 
- #1185 Validate optical probe correlator and verifier inputs 
- #1184 Detect Android 11 TLS wireless ADB properties in prima_con_mode.py 
- #1183 fix(prima_monitor_probe): verify per-frame sll_hatype via recvfrom 
- #1182 Harden Camera2BridgeBackend file reads and validate frame dimensions 
- #1181 chronometer: default monotonic clock to CLOCK_MONOTONIC_RAW 
- #1151 Merge branch 'main' into stitch/fix-insights-null-non-numeric-rssi-jm0-fa12bf33-6d9d-4a6b-

## 2026.12.28.5 (2026-12-28 20:02 MST)
- #1191 Merge remote-tracking branch 'origin/main' into stitch/fail-closed-audio-probe-gate-valida
- #1190 Share noise-floor guards and enforce fail-closed acoustic gates 
- #1189 Verify prior eviction HMAC before signing usb_pull_state.json 
- #1188 Fail closed in Stage 2 ultrasonic sweep report profile loader 
- #1187 Serialize RF calibration updates with LabInstanceLock 
- #1186 Detect MSG_TRUNC and fail closed in WpaSignalClient 
- #1185 Validate optical probe correlator and verifier inputs 
- #1184 Detect Android 11 TLS wireless ADB properties in prima_con_mode.py 
- #1183 fix(prima_monitor_probe): verify per-frame sll_hatype via recvfrom 
- #1182 Harden Camera2BridgeBackend file reads and validate frame dimensions 
- #1181 chronometer: default monotonic clock to CLOCK_MONOTONIC_RAW 
- #1151 Merge branch 'main' into stitch/fix-insights-null-non-numeric-rssi-jm0-fa12bf33-6d9d-4a6b-

## 2026.12.28.5 (2026-12-28 19:27 MST)
- #1191 Merge remote-tracking branch 'origin/main' into stitch/fail-closed-audio-probe-gate-valida
- #1190 Share noise-floor guards and enforce fail-closed acoustic gates 
- #1189 Verify prior eviction HMAC before signing usb_pull_state.json 
- #1188 Fail closed in Stage 2 ultrasonic sweep report profile loader 
- #1187 Serialize RF calibration updates with LabInstanceLock 
- #1186 Detect MSG_TRUNC and fail closed in WpaSignalClient 
- #1185 Validate optical probe correlator and verifier inputs 
- #1184 Detect Android 11 TLS wireless ADB properties in prima_con_mode.py 
- #1183 fix(prima_monitor_probe): verify per-frame sll_hatype via recvfrom 
- #1182 Harden Camera2BridgeBackend file reads and validate frame dimensions 
- #1181 chronometer: default monotonic clock to CLOCK_MONOTONIC_RAW 
- #1151 Merge branch 'main' into stitch/fix-insights-null-non-numeric-rssi-jm0-fa12bf33-6d9d-4a6b-

## 2026.12.28.5 (2026-12-28 18:51 MST)
- #1191 Merge remote-tracking branch 'origin/main' into stitch/fail-closed-audio-probe-gate-valida
- #1190 Share noise-floor guards and enforce fail-closed acoustic gates 
- #1189 Verify prior eviction HMAC before signing usb_pull_state.json 
- #1188 Fail closed in Stage 2 ultrasonic sweep report profile loader 
- #1187 Serialize RF calibration updates with LabInstanceLock 
- #1186 Detect MSG_TRUNC and fail closed in WpaSignalClient 
- #1185 Validate optical probe correlator and verifier inputs 
- #1184 Detect Android 11 TLS wireless ADB properties in prima_con_mode.py 
- #1183 fix(prima_monitor_probe): verify per-frame sll_hatype via recvfrom 
- #1182 Harden Camera2BridgeBackend file reads and validate frame dimensions 
- #1181 chronometer: default monotonic clock to CLOCK_MONOTONIC_RAW 
- #1151 Merge branch 'main' into stitch/fix-insights-null-non-numeric-rssi-jm0-fa12bf33-6d9d-4a6b-

## 2026.12.28.5 (2026-12-28 17:40 MST)
- #1191 Merge remote-tracking branch 'origin/main' into stitch/fail-closed-audio-probe-gate-valida
- #1190 Share noise-floor guards and enforce fail-closed acoustic gates 
- #1189 Verify prior eviction HMAC before signing usb_pull_state.json 
- #1188 Fail closed in Stage 2 ultrasonic sweep report profile loader 
- #1187 Serialize RF calibration updates with LabInstanceLock 
- #1186 Detect MSG_TRUNC and fail closed in WpaSignalClient 
- #1185 Validate optical probe correlator and verifier inputs 
- #1184 Detect Android 11 TLS wireless ADB properties in prima_con_mode.py 
- #1183 fix(prima_monitor_probe): verify per-frame sll_hatype via recvfrom 
- #1182 Harden Camera2BridgeBackend file reads and validate frame dimensions 
- #1181 chronometer: default monotonic clock to CLOCK_MONOTONIC_RAW 
- #1151 Merge branch 'main' into stitch/fix-insights-null-non-numeric-rssi-jm0-fa12bf33-6d9d-4a6b-

## 2026.12.28.5 (2026-12-28 17:05 MST)
- #1191 Merge remote-tracking branch 'origin/main' into stitch/fail-closed-audio-probe-gate-valida
- #1190 Share noise-floor guards and enforce fail-closed acoustic gates 
- #1189 Verify prior eviction HMAC before signing usb_pull_state.json 
- #1188 Fail closed in Stage 2 ultrasonic sweep report profile loader 
- #1187 Serialize RF calibration updates with LabInstanceLock 
- #1186 Detect MSG_TRUNC and fail closed in WpaSignalClient 
- #1185 Validate optical probe correlator and verifier inputs 
- #1184 Detect Android 11 TLS wireless ADB properties in prima_con_mode.py 
- #1183 fix(prima_monitor_probe): verify per-frame sll_hatype via recvfrom 
- #1182 Harden Camera2BridgeBackend file reads and validate frame dimensions 
- #1181 chronometer: default monotonic clock to CLOCK_MONOTONIC_RAW 
- #1151 Merge branch 'main' into stitch/fix-insights-null-non-numeric-rssi-jm0-fa12bf33-6d9d-4a6b-

## 2026.12.28.5 (2026-12-28 16:30 MST)
- #1190 Share noise-floor guards and enforce fail-closed acoustic gates 
- #1189 Verify prior eviction HMAC before signing usb_pull_state.json 
- #1188 Fail closed in Stage 2 ultrasonic sweep report profile loader 
- #1187 Serialize RF calibration updates with LabInstanceLock 
- #1186 Detect MSG_TRUNC and fail closed in WpaSignalClient 
- #1185 Validate optical probe correlator and verifier inputs 
- #1184 Detect Android 11 TLS wireless ADB properties in prima_con_mode.py 
- #1183 fix(prima_monitor_probe): verify per-frame sll_hatype via recvfrom 
- #1182 Harden Camera2BridgeBackend file reads and validate frame dimensions 
- #1181 chronometer: default monotonic clock to CLOCK_MONOTONIC_RAW 
- #1151 Merge branch 'main' into stitch/fix-insights-null-non-numeric-rssi-jm0-fa12bf33-6d9d-4a6b-

## 2026.12.28.5 (2026-12-28 15:55 MST)
- #1190 Share noise-floor guards and enforce fail-closed acoustic gates 
- #1189 Verify prior eviction HMAC before signing usb_pull_state.json 
- #1188 Fail closed in Stage 2 ultrasonic sweep report profile loader 
- #1187 Serialize RF calibration updates with LabInstanceLock 
- #1186 Detect MSG_TRUNC and fail closed in WpaSignalClient 
- #1185 Validate optical probe correlator and verifier inputs 
- #1184 Detect Android 11 TLS wireless ADB properties in prima_con_mode.py 
- #1183 fix(prima_monitor_probe): verify per-frame sll_hatype via recvfrom 
- #1182 Harden Camera2BridgeBackend file reads and validate frame dimensions 
- #1181 chronometer: default monotonic clock to CLOCK_MONOTONIC_RAW 
- #1151 Merge branch 'main' into stitch/fix-insights-null-non-numeric-rssi-jm0-fa12bf33-6d9d-4a6b-

## 2026.12.28.5 (2026-12-28 15:02 MST)
- #1151 Merge branch 'main' into stitch/fix-insights-null-non-numeric-rssi-jm0-fa12bf33-6d9d-4a6b-

## 2026.12.28.5 (2026-12-28 12:38 MST)
- #1151 Merge branch 'main' into stitch/fix-insights-null-non-numeric-rssi-jm0-fa12bf33-6d9d-4a6b-

## 2026.12.28.5 (2026-12-28 11:59 MST)
- (no PR merges in this window)

## 2026.12.28.5 (2026-12-28 11:22 MST)
- (no PR merges in this window)

## 2026.12.28.5 (2026-12-28 10:45 MST)
- (no PR merges in this window)

## 2026.12.28.5 (2026-12-28 10:08 MST)
- (no PR merges in this window)

## 2026.12.28.5 (2026-12-28 09:32 MST)
- #1169 Merge remote-tracking branch 'origin/main' into stitch/fix-hud-overflow-rotation-pinned-lo

## 2026.12.28.4 (2026-12-28 09:06 MST)
- #1146 Merge branch 'main' into stitch/defer-signing-key-creation-jm0-d936e4c1-4dfb-47f6-9fe6-663
- #1180 Update amap rem font-size audit count for .drag-grip 
- #1179 Merge remote-tracking branch 'origin/main' into stitch/fix-boot-teardown-resource-leaks-jm
- #1178 Merge branch 'main' into stitch/es5-map-loader-timeout-backoff-retry-jm0-d9f55508-4173-463
- #1177 Merge branch 'main' into stitch/fix-hud-overflow-pill-cycling-jm1-3a1998bd-76dc-47e3-9518-
- #1176 Merge branch 'main' into stitch/add-rest-bridge-poll-watchdog-jm1-c94ce1d7-3d8b-4acc-a008-
- #1175 Merge branch 'main' into stitch/fix-deck-fetch-same-origin-credentials-jm1-f33e5995-9d69-4

## 2026.12.28.3 (2026-12-28 08:34 MST)
- #1174 Merge branch 'main' into stitch/fix-fmcw-chirp-sync-gate2-jm1-2c547ea4-8521-4689-a438-941d
- #1173 Merge branch 'main' into stitch/fix-passband-per-rate-auto-load-jm0-6e0e0afe-64ea-4db4-a1a
- #1172 Merge branch 'main' into stitch/fix-tone-analysis-fft-noise-guards-jm0-d6ac2b59-dd28-4fa7-
- #1171 Merge branch 'main' into stitch/preserve-recon01-operator-name-jm0-5f93bbc5-227c-4858-936f
- #1170 Merge branch 'main' into stitch/fix-unlatch-camera2-bridge-on-standby-jm0-ef1c3028-366c-43
- #1168 Authenticate USB eviction records with domain-separated HMAC-SHA256 
- #1167 Fail closed on WAV mismatch and null spectrum in acoustic probe 
- #1165 Fix async background fetch race in live-link browser test 
- #1164 Harden wireless ADB serial detection and USB target matching 
- #1163 Merge branch 'main' into stitch/track-cumulative-kernel-slew-jm1-e19810b0-a027-4462-98ed-e
- #1162 Merge remote-tracking branch 'origin/main' into stitch/scale-amap-room-label-baselines-wid
- #1161 Merge remote-tracking branch 'origin/main' into stitch/fix-close-raw-socket-and-non-finite
- #1159 Fix RF room map ordering, baseline_var validation, and strict JSON 
- #1158 Add capped-backoff reconnect and standby heartbeat in Camera2LumaProducer 
- #1157 Harden state-file, restore, and refusal guards in wifi_monitor_probe 
- #1156 fix(kernel_tier1): separate signal traps from exit cleanup in swap_boot_kernel.sh 
- #1155 fix(kernel_tier1): reject directory targets and normalize trailing-slash symlinks 
- #1154 Prevent field cache error poisoning, window freeze, and ETag blocking 
- #1153 Gate boot splash hydration on live telemetry 
- #1152 Merge remote-tracking branch 'origin/main' into stitch/harden-gate-2-freshness-bounds-cons
- #1150 Fix RTL-SDR soak PID tracking and full cmdline matching 
- #1149 Enforce full section, provenance, and command validation in panel manifest 
- #1148 kernel_tier1: wrap makedirs and mkstemp in _atomic_write_json try block 

## 2026.12.28.2 (2026-12-28 07:16 MST)
- #1145 Harden QMI, diag, and panel manifest validators 
- #1144 Fail closed on corrupt manifests and fastboot device errors 
- #1143 Fix contact drawer note input reflow and button spacing on mobile 
- #1141 Merge branch 'main' into stitch/abort-capture-on-watchdog-failure-jm1-3cbd8a67-c76b-4cf2-9
- #1140 Verify wpa_state via STATUS before /proc/net/wireless fallback 
- #1139 Merge branch 'main' into stitch/expand-hud-overflow-pill-hit-target-jm1-739e25fc-6af4-4c7d
- #1138 Merge branch 'main' into stitch/wrap-presence-contact-chips-jm0-6f4057bf-f3bf-40da-bc73-b3
- #1137 Merge branch 'main' into stitch/fix-operator-roster-card-overflow-jm0-e7285447-4599-408d-a
- #1136 Validate duration_s and bin_ms upfront and guard packet source teardown 

## 2026.12.28.1 (2026-12-28 06:44 MST)
- #1135 Enforce reset boundaries for vector-less standby records in rf_room_map 
- #1132 Restrict RTL-SDR adapter to active mode captures 
- #1131 Validate finite RF sample timestamps in parser and scorer 
- #1129 Use indexed queries in contact and meta APIs 
- #1128 Reset WebSocket drop counter and add bounded poll-to-WebSocket recovery 
- #1127 Pre-bucket /api/heat in SQLite with node-scoped join and ?node_id= filter 

## 2026.12.27.2 (2026-12-27 11:13 MST)
- #1046 fix(chronometer): preserve monotonic anchor and reject stepped repolls in LanNtpServer 

## 2026.12.27.1 (2026-12-27 10:16 MST)
- #1124 Make WI-FI, LTE, and ALERTS renderers respect Time Machine replay 
- #1122 Adaptive text-measured HUD scope callouts with stem-aware placement 
- #1116 Prune stale HUD hover and make +N LOCK overflow pill interactive 
- #1120 Bucket rssi_hist in SQLite and cache /api/field snapshots with ETag 
- #1119 Push 24-hour insights aggregation into SQLite 
- #1118 Enforce reachability and dimming guards in map sheet and turnOn 
- #1117 fix(hud): schedule SLEEP HUD scope redraw on heartbeat recovery 
- #1115 Filter same-inode SIB1 cursor resets by last_sib1_ts 
- #1114 Hydrate saved SLEEP scene before cached startup render 
- #1112 Cancel active tray lamp drags in MapCore.undo 

## 2026.12.26.12 (2026-12-26 22:05 MST)
- #1110 Gate operator rig rAF loop on active state and alert pulse 
- #1085 Merge branch 'main' into stitch/scale-presence-matrix-cells-rem-jm1-ab05e791-a169-4fb8-811
- #1109 Update HUD callout lane expectations in test_spectrum_projection.py 

## 2026.12.26.11 (2026-12-26 21:31 MST)
- #1056 Merge remote-tracking branch 'origin/main' into stitch/fix-amap-sheet-contrast-chips-viewp

## 2026.12.26.10 (2026-12-26 20:55 MST)
- #1105 fix(acoustic_probe): match FMCW edge floor gain to coherent sweep FFT 
- #1103 Require explicit LIVE or STANDBY status in Android bridges 
- #1102 Merge remote-tracking branch 'origin/main' into stitch/wrap-command-palette-ssids-jm1-9fc3
- #1101 Bound apartment map toast inside stage and mobile viewport 
- #1100 fix(rtl_sdr): track all soak PID transitions, deaths, and absent daemons 

## 2026.12.26.9 (2026-12-26 19:57 MST)
- #1099 Verify captured WAV sample rate and non-null metrics in ultrasonic lab 
- #1098 Gate vault sealing key creation and live state on sealed segments 
- #1097 Add finiteness guards to 9DOF fusion and barometer updates 
- #1096 fix(optical_probe): reject non-finite and boolean values in verifier 
- #1095 Harden sensor probe barometer, heading, and state verification checks 
- #1094 vault_sentinel: fail fast on unreadable trace_pipe and report standby state 
- #1093 Merge remote-tracking branch 'origin/main' into stitch/rfmap-validate-calibration-fail-clo
- #1092 Merge branch 'main' into stitch/fix-rf-scope-header-metadata-wrap-jm1-d4f0d7aa-6c45-48a3-a
- #1091 Expose canvas drag cancel hook and guard edit exit, undo, and destroy 
- #1090 Filter unmapped animations on restore and layout sync 
- #1089 Merge remote-tracking branch 'origin/main' into stitch/delegate-entry-rollback-to-restore-
- #1087 Wrap overlay headers and key-value body text in Chrome 56 CSS 
- #1086 Flush recent observations on roam resets and skip warmup frames 
- #1084 mainline_probe: handle read errors and fail closed on unsafe manifests 
- #1083 Clamp calibration delay and abort on fatal WPA errors 
- #1082 Merge branch 'main' into stitch/fix-sleep-mute-and-hud-redraws-jm0-983bac29-ffa3-4cdb-9ff5
- #1081 Merge branch 'main' into stitch/fix-sta-settle-errors-gate-wifi-recovered-jm1-f4dd42ab-22f
- #1080 Maintain rssi_hist_keys last-seen table for single-query 24h /api/hists 

## 2026.12.26.8 (2026-12-26 18:48 MST)
- #1079 Preserve rollback state and surface failed restore in wifi_monitor_probe 
- #1078 Fix LTE sparkline scaling and Time Machine replay filtering in updateSparkNode 
- #1076 fix(rf_room_map): track newest fresh record before vector filtering 
- #1075 rfmap: add shared variance validation to scorer and snapshot parser 
- #1074 Guard x.arc call in hudScopeLoop for minimal mock canvas contexts 
- #1073 Allowlist CAPTURING state and validate status timestamp in read_rtl_sdr_adapter 
- #1072 Reject non-COMPLETED wpa_state in Wi-Fi motion lab 
- #1071 Give STA link-up retries an independent timeout budget 

## 2026.12.26.7 (2026-12-26 18:10 MST)
- #1069 Align sensor orientation lookback with Wi-Fi window and rotated backups 
- #1068 Gate BSSID perturbation vectors by scan recency 
- #1067 Fail closed on STA settle errors and gate recovery in prima_monitor_probe 
- #1066 kernel_tier1: stage rollback backup files until repack verification succeeds 
- #1064 fix(amap): unify WebSocket auth completion and retry stalled layout pulls 
- #1063 Guard brightness drag and seed off lamps at 0% 
- #1062 kernel_tier1: fail closed on corrupt or unreadable kernel files 
- #1061 Use SQLite time-bucketed decimation for PHY history in hist_bundle 
- #1060 Scope idx_events_kind_data to partial index for NEW_BSSID events 
- #1059 Reap timed-out guard child and probe power_supply only 
- #1058 Restrict umask when creating deck.log in launch_keep.sh and stage2 
- #1057 Guard CW Doppler scoring and Gate 2 on FFT resolution 
- #1055 Decouple live alerts and status pill from Time Machine replay 
- #1054 Enforce RTL-SDR byte-loss cap and early-exit failure 
- #1053 Merge remote-tracking branch 'origin/main' into stitch/hud-offscreen-backdrop-terrain-cach
- #1047 Merge remote-tracking branch 'origin/main' into stitch/freeze-field-loop-filter-tm-markers
- #1045 Add boot-ID and monotonic-reset lock checks to watchdog and PIL 

## 2026.12.26.6 (2026-12-26 16:32 MST)
- #1051 Gate kiosk display polling with sysfs fast path and monotonic clock 
- #1050 Anchor FIELD watch rings, labels, and event pulses to replay time 
- #1049 Preserve monotonic timing and telemetry-gated ridges in Sleep mode 
- #1048 Cap edit hint height and enforce tray minimum height floor 
- #1044 Skip rate anomaly scoring on truncated poll windows in TracepointSentinel 

## 2026.12.26.5 (2026-12-26 15:49 MST)
- #1043 Use rem-scaled column tracks inside contact table scroll wrappers 
- #1042 hud: collision-free greedy lane allocator with horizontal dodge and overflow pill 
- #1041 Fail closed on unreadable, truncated, and repeated dmesg VBUS checks 
- #1040 fix(acoustic_probe): replace fixed FMCW edge ratio floor with noise-referenced check 
- #1039 Recompute sheetMode and swatch state in syncSheet 
- #1038 Fix HF sweep per-rate probing and hardware assumption checks 
- #1037 Track production daemon restarts in RTL-SDR soak and enforce zero restarts in Gate 3 
- #1036 Enforce causal timestamp bounds in tmCons replay filtering 
- #1035 Re-anchor sensor event timestamps per slot on clock drift 
- #1034 Load rotated JSONL backups and skip corrupt lines in sensor probe verifier 

## 2026.12.26.4 (2026-12-26 15:11 MST)
- #1033 Merge remote-tracking branch 'origin/main' into stitch/wrap-hud-alerts-and-intel-ticker-jm

## 2026.12.26.3 (2026-12-26 14:01 MST)
- #1030 Allow operator dock bio scrolling and wrapping at 200% text scale 
- #1029 Guard map animation offline start, deferred recovery, removal, and all-off 
- #1028 Handle layout save errors and reset sync state on origin switches 
- #1027 Enforce Time Machine cutoff in FIELD clicks and replay-relative toasts 
- #1026 Convert remaining inline pixel font sizes to rem units 
- #1025 Enable flexbox wrapping on desktop telemetry ribbon 

## 2026.12.26.2 (2026-12-26 08:47 MST)
- #1015 Merge remote-tracking branch 'origin/main' into stitch/unified-replay-time-hud-timeline-jm
- #1012 Merge remote-tracking branch 'origin/main' into stitch/merge-polls-skip-anim-refresh-jm1-e
- #1008 Merge remote-tracking branch 'origin/main' into stitch/fix-sleep-scene-quieting-and-hydrat
- #1005 Merge remote-tracking branch 'origin/main' into stitch/fix-chrome56-map-overlay-css-flatma
- #1002 Merge branch 'main' into stitch/settle-iface-type-before-link-up-retries-jm1-64ec38d1-a355
- #996 Merge branch 'main' into stitch/fix-field-loop-future-rings-scanline-jm1-265b6d4d-065c-432
- #980 Merge branch 'main' into stitch/filter-gnss-init-guard-provenance-jm0-f8ae1d6e-5a51-4612-9

## 2026.12.26.1 (2026-12-26 07:47 MST)
- #994 Stub drawBootBandLabel in test_spectrum_projection boot tick harness 
- #971 Fix boot tick Node harness after drawBootBandLabel merge 
- #968 test(spectrum): stub drawBootBandLabel in boot tick Node harness 
- #914 Enforce non-LIVE and stale-state guards in read_lte_phy_adapter 
- #890 Add boot ID and monotonic reset checks to rotation locks 
- #872 Require readable baselines and snapshot coverage before profile writes 
- #871 Harden Vault Sentinel verifier and rollover input checks 
- #797 Merge remote-tracking branch 'origin/main' into stitch/fix-guard-stop-pid-verification-jm1
- #708 Gate rf_collector prune timer on completed runs and allow boot-hour pruning 
- #700 Stub drawBootBandLabel in test_spectrum_projection boot tick Node harness 
- #697 Refresh sensor bridge clock anchor, guard future ages, and persist APK keystore 
- #690 Stub drawBootBandLabel in test_spectrum_projection boot tick harness 
- #692 Use monotonic sliding-window regression in RtcDriftMonitor 
- #689 Guard Tier-1 backups and resolve tool symlinks 
- #687 Honor half-duplex mode in HF sweep and align modem window payload limits 
- #681 test(spectrum): stub drawBootBandLabel in boot tick Node harness 
- #674 Stub drawBootBandLabel in test_spectrum_projection boot tick harness 
- #685 Unify 3GPP TS 36.101 EARFCN tables and fix modem_log.py 
- #680 test: include transmitter identity in rotated RTL-SDR adapter test 
- #677 Fall back to Home Assistant REST API and validate webhook URLs 
- #671 Verify rndis_keep.py trust and gate deck.log in stage2 and launch_keep.sh 
- #664 ci: re-trigger pr-gate for backlog PR (empty commit) 
- #655 Harden prima monitor probe transport and capture guards 
- #642 Compact phone chrome, fix Wi-Fi header clipping, and raise dimmed contrast 
- #633 Show responsive edit panel below 1100px in apartment map 
- #616 talk_ptt: add SIGTERM cleanup handler and millisecond WAV naming 
- #615 Add timeout watchdog, generation guard, and state whitelist to voice poller 
- #1022 Fix test_spectrum_projection.py boot tick Node harness for drawBootBandLabel 
- #1021 ci: run Tier-1 kernel script tests in pr-gate workflow 
- #1020 Unify LTE contacts on c:<pci> with per-EARFCN waterfall tracks 
- #1018 Bound cells scan and timestamp-merge LTE contact facts 
- #1017 Stub drawBootBandLabel in test_spectrum_projection boot tick harness 
- #1016 Compact responsive boot slot budget and pin #bootCanvas to viewport 
- #1014 Merge remote-tracking branch 'origin/main' into stitch/sync-open-map-sheets-jm1-04392665-9
- #1013 Add top-bar TM toggle, close control, and button semantics 
- #1011 Unify Wi-Fi heatmap target height across canvas sync and paintHeat 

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

