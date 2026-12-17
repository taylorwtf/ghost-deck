#!/system/bin/sh
# host_bridge.sh - Root-owned Android host bridge daemon for Ubuntu chroot actions and telemetry.
#
# Runs in the Android host namespace (supervised by boot/99-deck.sh).
# Communicates with chroot Python daemons exclusively via a root-only (0700, uid 0)
# bind-mounted bridge directory containing:
#   requests/   - typed JSON action requests from chroot
#   responses/  - atomic JSON action responses from host
#   snapshots/  - atomic JSON telemetry snapshots (wifi.json, location.json, bridge_status.json)
#
# Security invariants:
#   - Rejects unknown actions, arbitrary shell commands, invalid parameters, and symlinked files.
#   - Never uses eval or passes request content into sh -c.
#   - Enforces timeouts on every Android command.
#   - Uses same-directory temp files + atomic mv for all writes.

CH="${CH:-/data/local/linux}"
BRIDGE_DIR="${BRIDGE_DIR:-/data/adb/edge-core/host-bridge}"
REQ_DIR="$BRIDGE_DIR/requests"
RESP_DIR="$BRIDGE_DIR/responses"
SNAP_DIR="$BRIDGE_DIR/snapshots"

SENT_DIR="${SENT_DIR:-/data/adb/edge-core}"
TALK_HOST_DIR="${TALK_HOST_DIR:-$CH/data/local/talk}"
GUARD_SCRIPT="${GUARD_SCRIPT:-/data/adb/modules/tb-x704v-edge/guard.sh}"
CHROOT_UP_SCRIPT="${CHROOT_UP_SCRIPT:-/data/adb/modules/tb-x704v-edge/chroot-up.sh}"
STAGE2_SERVICE_SH="${STAGE2_SERVICE_SH:-/data/adb/modules/tb-x704v-stage2/service.sh}"

BIN_SH="${BIN_SH:-/system/bin/sh}"
BIN_DUMPSYS="${BIN_DUMPSYS:-/system/bin/dumpsys}"
BIN_AM="${BIN_AM:-/system/bin/am}"
BIN_INPUT="${BIN_INPUT:-/system/bin/input}"
BIN_WM="${BIN_WM:-/system/bin/wm}"
BIN_TINYCAP="${BIN_TINYCAP:-/system/bin/tinycap}"
BIN_PKILL="${BIN_PKILL:-pkill}"

BRIDGE_EXPECTED_UID="${BRIDGE_EXPECTED_UID:-0}"
WIFI_POLL_S="${WIFI_POLL_S:-10}"
LOCATION_POLL_S="${LOCATION_POLL_S:-10}"
CMD_TIMEOUT_S="${CMD_TIMEOUT_S:-10}"
DUMPSYS_TIMEOUT_S="${DUMPSYS_TIMEOUT_S:-15}"
CHROOT_UP_TIMEOUT_S="${CHROOT_UP_TIMEOUT_S:-30}"
KIOSK_SLEEP_S="${KIOSK_SLEEP_S:-2}"
RESTART_DELAY_S="${RESTART_DELAY_S:-1}"
LOOP_SLEEP_S="${LOOP_SLEEP_S:-1}"
MAX_PTT_DUR_S="${MAX_PTT_DUR_S:-65}"
RESP_TTL_S="${RESP_TTL_S:-300}"

PTT_PID=""
PTT_START_TS=0
PTT_FILE=""
LAST_WIFI_TS=0
LAST_LOC_TS=0
BRIDGE_ERR=""

bridge_log() {
  printf '[host_bridge] %s\n' "$1" >&2
}

now_epoch() {
  date +%s
}

# Portable lstat helpers (Toybox, BusyBox, GNU coreutils -c, BSD -f)
hb_get_uid() {
  _p="$1"
  _out=$(stat -c '%u' "$_p" 2>/dev/null) || _out=$(stat -f '%u' "$_p" 2>/dev/null) || return 1
  case "$_out" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_out"
}

hb_get_mode() {
  _p="$1"
  _out=$(stat -c '%a' "$_p" 2>/dev/null) || _out=$(stat -f '%Lp' "$_p" 2>/dev/null) || return 1
  case "$_out" in
    ''|*[!0-7]*) return 1 ;;
  esac
  printf '%s\n' "$_out"
}

hb_verify_regular_file() {
  _f="$1"
  _expected_uid="${2:-$BRIDGE_EXPECTED_UID}"
  BRIDGE_ERR=""

  if [ -z "$_f" ]; then
    BRIDGE_ERR="empty path"
    return 1
  fi
  if [ -L "$_f" ]; then
    BRIDGE_ERR="symlink rejected: $_f"
    return 1
  fi
  if [ ! -f "$_f" ]; then
    BRIDGE_ERR="not a regular file: $_f"
    return 1
  fi
  _uid=$(hb_get_uid "$_f") || {
    BRIDGE_ERR="stat uid failed: $_f"
    return 1
  }
  if [ "$_uid" != "$_expected_uid" ]; then
    BRIDGE_ERR="uid $_uid != expected $_expected_uid: $_f"
    return 1
  fi
  _mode=$(hb_get_mode "$_f") || {
    BRIDGE_ERR="stat mode failed: $_f"
    return 1
  }
  if [ $(( (0$_mode) & 0022 )) -ne 0 ]; then
    BRIDGE_ERR="unsafe writable mode $_mode: $_f"
    return 1
  fi
  return 0
}

hb_verify_dir() {
  _d="$1"
  _expected_uid="${2:-$BRIDGE_EXPECTED_UID}"
  BRIDGE_ERR=""

  if [ -z "$_d" ]; then
    BRIDGE_ERR="empty dir"
    return 1
  fi
  if [ -L "$_d" ]; then
    BRIDGE_ERR="dir is symlink: $_d"
    return 1
  fi
  if [ ! -d "$_d" ]; then
    BRIDGE_ERR="dir missing: $_d"
    return 1
  fi
  _uid=$(hb_get_uid "$_d") || {
    BRIDGE_ERR="stat uid failed: $_d"
    return 1
  }
  if [ "$_uid" != "$_expected_uid" ]; then
    BRIDGE_ERR="dir uid $_uid != expected $_expected_uid: $_d"
    return 1
  fi
  _mode=$(hb_get_mode "$_d") || {
    BRIDGE_ERR="stat mode failed: $_d"
    return 1
  }
  if [ $(( (0$_mode) & 0077 )) -ne 0 ]; then
    BRIDGE_ERR="dir $_d mode $_mode not root-only (0700)"
    return 1
  fi
  return 0
}

# Run a command with a hard timeout in seconds.
# Returns 124 on timeout, or the command's exit status.
run_with_timeout() {
  _secs="$1"
  shift
  if command -v timeout >/dev/null 2>&1; then
    timeout "$_secs" "$@"
    return $?
  fi
  "$@" &
  _cmd_pid=$!
  _elapsed=0
  while kill -0 "$_cmd_pid" 2>/dev/null; do
    if [ "$_elapsed" -ge "$_secs" ]; then
      kill -TERM "$_cmd_pid" 2>/dev/null
      sleep 1
      kill -KILL "$_cmd_pid" 2>/dev/null
      wait "$_cmd_pid" 2>/dev/null
      return 124
    fi
    sleep 1
    _elapsed=$((_elapsed + 1))
  done
  wait "$_cmd_pid"
  return $?
}

# Atomically write stdin to $1 using a temporary file in the same directory.
atomic_write_stdin() {
  _dst="$1"
  _dir=$(dirname "$_dst")
  _base=$(basename "$_dst")
  _tmp="$_dir/.tmp.${_base}.$$"
  if [ -L "$_dst" ]; then
    bridge_log "refusing atomic write to symlink $_dst"
    return 1
  fi
  cat > "$_tmp" || { rm -f "$_tmp"; return 1; }
  chmod 600 "$_tmp" 2>/dev/null || true
  mv -f "$_tmp" "$_dst" || { rm -f "$_tmp"; return 1; }
  return 0
}

json_escape() {
  printf '%s' "$1" | awk '
    BEGIN { ORS="" }
    {
      gsub(/\\/, "\\\\")
      gsub(/"/, "\\\"")
      gsub(/\r/, "")
      gsub(/\t/, "\\t")
      if (NR > 1) printf "\\n"
      printf "%s", $0
    }
  '
}

write_response() {
  _id="$1"
  _action="$2"
  _ok="$3"
  _extra="$4"
  if [ -z "$_id" ]; then
    return 0
  fi
  case "$_id" in
    *[!A-Za-z0-9_-]*) return 1 ;;
  esac
  _ts=$(now_epoch)
  _act_esc=$(json_escape "$_action")
  if [ -n "$_extra" ]; then
    printf '{"id":"%s","action":"%s","ok":%s,"ts":%s,%s}\n' \
      "$_id" "$_act_esc" "$_ok" "$_ts" "$_extra" | atomic_write_stdin "$RESP_DIR/${_id}.json"
  else
    printf '{"id":"%s","action":"%s","ok":%s,"ts":%s}\n' \
      "$_id" "$_act_esc" "$_ok" "$_ts" | atomic_write_stdin "$RESP_DIR/${_id}.json"
  fi
}

write_bridge_status() {
  _ts=$(now_epoch)
  _ptt="false"
  if [ -n "$PTT_PID" ] && kill -0 "$PTT_PID" 2>/dev/null; then
    _ptt="true"
  fi
  printf '{"ts":%s,"pid":%s,"status":"LIVE","ptt_active":%s}\n' \
    "$_ts" "$$" "$_ptt" | atomic_write_stdin "$SNAP_DIR/bridge_status.json"
}

init_bridge_dirs() {
  for _d in "$BRIDGE_DIR" "$REQ_DIR" "$RESP_DIR" "$SNAP_DIR"; do
    if [ -L "$_d" ]; then
      bridge_log "FATAL: bridge path $_d is a symlink"
      return 1
    fi
    if [ ! -d "$_d" ]; then
      mkdir -p "$_d" || return 1
    fi
    chmod 700 "$_d" 2>/dev/null || return 1
    hb_verify_dir "$_d" "$BRIDGE_EXPECTED_UID" || {
      bridge_log "FATAL: $BRIDGE_ERR"
      return 1
    }
  done
  return 0
}

# --- Telemetry snapshot pollers ---

poll_wifi_snapshot() {
  _ts=$(now_epoch)
  _tmp_raw="$SNAP_DIR/.wifi_raw.$$"
  if run_with_timeout "$DUMPSYS_TIMEOUT_S" "$BIN_DUMPSYS" wifi > "$_tmp_raw" 2>/dev/null; then
    awk -v ts="$_ts" '
      function esc(s) {
        gsub(/\\/, "\\\\", s)
        gsub(/"/, "\\\"", s)
        gsub(/\r/, "", s)
        gsub(/\t/, "\\t", s)
        return s
      }
      BEGIN {
        rssi = "null"
        started = 0
        n = 0
      }
      {
        line = $0
        if (rssi == "null") {
          if (match(line, /rssi\[-?[0-9]+\]/)) {
            v = substr(line, RSTART + 5, RLENGTH - 6)
            rssi = v
          } else if (match(line, /[Ll]evel:[ \t]*-?[0-9]+/)) {
            s = substr(line, RSTART, RLENGTH)
            sub(/^[Ll]evel:[ \t]*/, "", s)
            rssi = s
          }
        }
        trimmed = line
        sub(/^[ \t]+/, "", trimmed)
        if (substr(trimmed, 1, 5) == "BSSID") {
          started = 1
          next
        }
        if (!started) next
        nf = split(trimmed, p, /[ \t]+/)
        if (nf < 5 || index(p[1], ":") == 0) {
          if (n > 0) started = 0
          next
        }
        if (p[2] !~ /^-?[0-9]+$/ || p[3] !~ /^-?[0-9]+$/) next
        ssid = "<hidden>"
        if (nf > 5) {
          ssid = p[5]
          for (i = 6; i < nf; i++) ssid = ssid " " p[i]
        }
        n++
        bssid_a[n] = p[1]
        mhz_a[n] = p[2]
        rssi_a[n] = p[3]
        ssid_a[n] = ssid
      }
      END {
        printf "{\"ts\":%s,\"ok\":true,\"rssi\":%s,\"bss\":[", ts, rssi
        for (i = 1; i <= n; i++) {
          if (i > 1) printf ","
          printf "{\"bssid\":\"%s\",\"mhz\":%s,\"rssi\":%s,\"ssid\":\"%s\"}",
            esc(bssid_a[i]), mhz_a[i], rssi_a[i], esc(ssid_a[i])
        }
        printf "]}\n"
      }
    ' "$_tmp_raw" | atomic_write_stdin "$SNAP_DIR/wifi.json"
  else
    _rc=$?
    _err="dumpsys_wifi_failed"
    if [ "$_rc" -eq 124 ]; then
      _err="dumpsys_wifi_timeout"
    fi
    printf '{"ts":%s,"ok":false,"error":"%s","rssi":null,"bss":[]}\n' \
      "$_ts" "$_err" | atomic_write_stdin "$SNAP_DIR/wifi.json"
  fi
  rm -f "$_tmp_raw"
}

poll_location_snapshot() {
  _ts=$(now_epoch)
  _tmp_raw="$SNAP_DIR/.loc_raw.$$"
  if run_with_timeout "$DUMPSYS_TIMEOUT_S" "$BIN_DUMPSYS" location > "$_tmp_raw" 2>/dev/null; then
    awk -v ts="$_ts" '
      function esc(s) {
        gsub(/\\/, "\\\\", s)
        gsub(/"/, "\\\"", s)
        gsub(/\r/, "", s)
        gsub(/\t/, "\\t", s)
        return s
      }
      BEGIN {
        in_block = 0
        raw = ""
      }
      {
        s = $0
        sub(/^[ \t]+/, "", s)
        if (substr(s, 1, 21) == "Last Known Locations:") {
          in_block = 1
          raw = raw esc($0) "\\n"
          next
        }
        if (substr(s, 1, 27) == "Last Known Locations Coarse" || substr(s, 1, 10) == "Geofences:") {
          in_block = 0
          next
        }
        if (in_block) {
          raw = raw esc($0) "\\n"
        }
      }
      END {
        printf "{\"ts\":%s,\"ok\":true,\"raw\":\"%s\"}\n", ts, raw
      }
    ' "$_tmp_raw" | atomic_write_stdin "$SNAP_DIR/location.json"
  else
    _rc=$?
    _err="dumpsys_location_failed"
    if [ "$_rc" -eq 124 ]; then
      _err="dumpsys_location_timeout"
    fi
    printf '{"ts":%s,"ok":false,"error":"%s","raw":""}\n' \
      "$_ts" "$_err" | atomic_write_stdin "$SNAP_DIR/location.json"
  fi
  rm -f "$_tmp_raw"
}

# --- Action handlers (explicit allowlist only) ---

handle_reload_kiosk() {
  _id="$1"
  run_with_timeout "$CMD_TIMEOUT_S" "$BIN_AM" force-stop com.local.deckkiosk >/dev/null 2>&1
  sleep "$KIOSK_SLEEP_S"
  if run_with_timeout "$CMD_TIMEOUT_S" "$BIN_AM" start -n com.local.deckkiosk/.MainActivity >/dev/null 2>&1; then
    write_response "$_id" "reload_kiosk" "true" '"status":"completed"'
  else
    write_response "$_id" "reload_kiosk" "false" '"error":"am_start_failed"'
  fi
}

handle_kiosk_recover() {
  _id="$1"
  run_with_timeout "$CMD_TIMEOUT_S" "$BIN_AM" force-stop com.local.deckkiosk >/dev/null 2>&1
  sleep "$KIOSK_SLEEP_S"
  run_with_timeout "$CMD_TIMEOUT_S" "$BIN_INPUT" keyevent 224 >/dev/null 2>&1
  run_with_timeout "$CMD_TIMEOUT_S" "$BIN_WM" dismiss-keyguard >/dev/null 2>&1
  if run_with_timeout "$CMD_TIMEOUT_S" "$BIN_AM" start -n com.local.deckkiosk/.MainActivity >/dev/null 2>&1; then
    write_response "$_id" "kiosk_recover" "true" '"status":"completed"'
  else
    write_response "$_id" "kiosk_recover" "false" '"error":"kiosk_recover_failed"'
  fi
}

handle_restart_chroot() {
  _id="$1"
  if [ -L "$CHROOT_UP_SCRIPT" ] || [ ! -f "$CHROOT_UP_SCRIPT" ]; then
    write_response "$_id" "restart_chroot" "false" '"error":"chroot_up_missing_or_untrusted"'
    return 1
  fi
  write_response "$_id" "restart_chroot" "true" '"status":"executing"'
  sleep "$RESTART_DELAY_S"
  run_with_timeout "$CMD_TIMEOUT_S" "$BIN_PKILL" -f deck_server >/dev/null 2>&1 || true
  run_with_timeout "$CHROOT_UP_TIMEOUT_S" "$BIN_SH" "$CHROOT_UP_SCRIPT" >/dev/null 2>&1
}

handle_guard_toggle() {
  _id="$1"
  _val="${2:-on}"
  case "$_val" in
    off)
      _pidf="$SENT_DIR/guard-daemon.pid"
      if [ -f "$_pidf" ] && [ ! -L "$_pidf" ]; then
        _pid=$(cat "$_pidf" 2>/dev/null | tr -d '[:space:]')
        case "$_pid" in
          ''|*[!0-9]*) ;;
          *) kill "$_pid" 2>/dev/null || true ;;
        esac
        printf '' | atomic_write_stdin "$_pidf"
      fi
      mkdir -p "$SENT_DIR" 2>/dev/null || true
      printf 'off 0 now' | atomic_write_stdin "$SENT_DIR/guard.state"
      write_response "$_id" "guard_toggle" "true" '"guard":"off"'
      ;;
    on)
      if [ -L "$GUARD_SCRIPT" ] || [ ! -f "$GUARD_SCRIPT" ]; then
        write_response "$_id" "guard_toggle" "false" '"error":"guard_script_missing"'
        return 1
      fi
      if run_with_timeout "$CMD_TIMEOUT_S" "$BIN_SH" "$GUARD_SCRIPT" >/dev/null 2>&1; then
        write_response "$_id" "guard_toggle" "true" '"guard":"on"'
      else
        write_response "$_id" "guard_toggle" "false" '"error":"guard_start_failed"'
      fi
      ;;
    *)
      write_response "$_id" "guard_toggle" "false" '"error":"invalid_guard_value"'
      return 1
      ;;
  esac
}

handle_persist_decode() {
  _id="$1"
  if [ -L "$STAGE2_SERVICE_SH" ] || [ ! -f "$STAGE2_SERVICE_SH" ]; then
    write_response "$_id" "persist_decode" "false" '"error":"service_sh_missing_or_symlink"'
    return 1
  fi
  if grep -q "lte_decode" "$STAGE2_SERVICE_SH" 2>/dev/null; then
    write_response "$_id" "persist_decode" "true" '"updated":false'
    return 0
  fi
  _sdir=$(dirname "$STAGE2_SERVICE_SH")
  _stmp="$_sdir/.service.sh.tmp.$$"
  if ! cp "$STAGE2_SERVICE_SH" "$_stmp" 2>/dev/null; then
    rm -f "$_stmp"
    write_response "$_id" "persist_decode" "false" '"error":"copy_failed"'
    return 1
  fi
  cat >> "$_stmp" <<'EOF'

pgrep -f lte_decode >/dev/null || {
  setsid sh -c 'chroot /data/local/linux /usr/bin/python3 -u /root/deck/lte_decode.py >> /data/local/deck.log 2>&1' </dev/null >/dev/null 2>&1 &
  echo "lte_decode launched pid=$!"
}
EOF
  if mv -f "$_stmp" "$STAGE2_SERVICE_SH" 2>/dev/null; then
    write_response "$_id" "persist_decode" "true" '"updated":true'
  else
    rm -f "$_stmp"
    write_response "$_id" "persist_decode" "false" '"error":"atomic_replace_failed"'
    return 1
  fi
}

stop_active_ptt() {
  if [ -n "$PTT_PID" ]; then
    if kill -0 "$PTT_PID" 2>/dev/null; then
      kill -INT "$PTT_PID" 2>/dev/null || true
      _w=0
      while [ "$_w" -lt 50 ] && kill -0 "$PTT_PID" 2>/dev/null; do
        sleep 0.1 2>/dev/null || sleep 1
        _w=$((_w + 1))
      done
      if kill -0 "$PTT_PID" 2>/dev/null; then
        kill -KILL "$PTT_PID" 2>/dev/null || true
      fi
    fi
    wait "$PTT_PID" 2>/dev/null || true
  fi
  PTT_PID=""
  PTT_START_TS=0
}

handle_ptt_start() {
  _id="$1"
  _fname="$2"
  case "$_fname" in
    talk_[0-9]*.wav)
      # Ensure only digits between talk_ and .wav
      _digits="${_fname#talk_}"
      _digits="${_digits%.wav}"
      case "$_digits" in
        ''|*[!0-9]*)
          write_response "$_id" "ptt_start" "false" '"error":"invalid_filename"'
          return 1
          ;;
      esac
      ;;
    *)
      write_response "$_id" "ptt_start" "false" '"error":"invalid_filename"'
      return 1
      ;;
  esac

  if [ -L "$TALK_HOST_DIR" ]; then
    write_response "$_id" "ptt_start" "false" '"error":"talk_dir_symlink"'
    return 1
  fi
  mkdir -p "$TALK_HOST_DIR" 2>/dev/null || {
    write_response "$_id" "ptt_start" "false" '"error":"talk_dir_create_failed"'
    return 1
  }
  _wav_path="$TALK_HOST_DIR/$_fname"
  if [ -L "$_wav_path" ]; then
    write_response "$_id" "ptt_start" "false" '"error":"wav_path_symlink"'
    return 1
  fi

  stop_active_ptt

  if [ ! -x "$BIN_TINYCAP" ]; then
    write_response "$_id" "ptt_start" "false" '"error":"tinycap_unavailable"'
    return 1
  fi

  "$BIN_TINYCAP" "$_wav_path" -D 0 -d 8 -c 1 -b 16 -r 16000 >/dev/null 2>&1 &
  PTT_PID=$!
  PTT_START_TS=$(now_epoch)
  PTT_FILE="$_wav_path"
  write_response "$_id" "ptt_start" "true" "\"filename\":\"$_fname\""
}

handle_ptt_stop() {
  _id="$1"
  _last_file="$PTT_FILE"
  stop_active_ptt
  _bytes=0
  if [ -n "$_last_file" ] && [ -f "$_last_file" ] && [ ! -L "$_last_file" ]; then
    _bytes=$(wc -c < "$_last_file" 2>/dev/null | tr -d '[:space:]')
    case "$_bytes" in
      ''|*[!0-9]*) _bytes=0 ;;
    esac
  fi
  PTT_FILE=""
  write_response "$_id" "ptt_stop" "true" "\"wav_bytes\":$_bytes"
}

check_ptt_timeout() {
  if [ -n "$PTT_PID" ]; then
    _now=$(now_epoch)
    if [ $((_now - PTT_START_TS)) -ge "$MAX_PTT_DUR_S" ]; then
      bridge_log "PTT exceeded max duration (${MAX_PTT_DUR_S}s); stopping pid=$PTT_PID"
      stop_active_ptt
      PTT_FILE=""
    fi
  fi
}

# Parse a flat JSON request file without eval/shell expansion.
# Outputs 5 tab-separated fields: status, id, action, value, filename
parse_request_json() {
  _file="$1"
  awk '
    BEGIN { content = "" }
    { content = content " " $0 }
    END {
      # Reject forbidden arbitrary command keys
      if (content ~ /"(cmd|command|shell|exec|sh|args|script)"[ \t]*:/) {
        print "FORBIDDEN_KEY\t\t\t\t"
        exit 0
      }
      # Extract allowed string fields strictly
      id = ""; action = ""; val = ""; fname = ""
      if (match(content, /"id"[ \t]*:[ \t]*"[^"]*"/)) {
        s = substr(content, RSTART, RLENGTH)
        sub(/^"id"[ \t]*:[ \t]*"/, "", s); sub(/"$/, "", s)
        id = s
      }
      if (match(content, /"action"[ \t]*:[ \t]*"[^"]*"/)) {
        s = substr(content, RSTART, RLENGTH)
        sub(/^"action"[ \t]*:[ \t]*"/, "", s); sub(/"$/, "", s)
        action = s
      }
      if (match(content, /"value"[ \t]*:[ \t]*"[^"]*"/)) {
        s = substr(content, RSTART, RLENGTH)
        sub(/^"value"[ \t]*:[ \t]*"/, "", s); sub(/"$/, "", s)
        val = s
      }
      if (match(content, /"filename"[ \t]*:[ \t]*"[^"]*"/)) {
        s = substr(content, RSTART, RLENGTH)
        sub(/^"filename"[ \t]*:[ \t]*"/, "", s); sub(/"$/, "", s)
        fname = s
      }
      if (action == "") {
        print "MISSING_ACTION\t" id "\t\t\t"
        exit 0
      }
      printf "OK\t%s\t%s\t%s\t%s\n", id, action, val, fname
    }
  ' "$_file"
}

process_request_file() {
  _req="$1"
  _base=$(basename "$_req")

  # Ignore temp/hidden files
  case "$_base" in
    .*|*.tmp*) return 0 ;;
    *.json) ;;
    *) return 0 ;;
  esac

  # Reject symlinks immediately without following
  if [ -L "$_req" ]; then
    bridge_log "SECURITY: rejected symlinked request $_req"
    rm -f "$_req"
    return 1
  fi

  if ! hb_verify_regular_file "$_req" "$BRIDGE_EXPECTED_UID"; then
    bridge_log "SECURITY: rejected untrusted request $_req ($BRIDGE_ERR)"
    rm -f "$_req"
    return 1
  fi

  _parsed=$(parse_request_json "$_req")
  rm -f "$_req"

  _status=$(printf '%s' "$_parsed" | awk -F '\t' '{print $1}')
  _id=$(printf '%s' "$_parsed" | awk -F '\t' '{print $2}')
  _action=$(printf '%s' "$_parsed" | awk -F '\t' '{print $3}')
  _val=$(printf '%s' "$_parsed" | awk -F '\t' '{print $4}')
  _fname=$(printf '%s' "$_parsed" | awk -F '\t' '{print $5}')

  # Fallback request id from filename stem if valid
  if [ -z "$_id" ]; then
    _stem="${_base%.json}"
    case "$_stem" in
      ''|*[!A-Za-z0-9_-]*) _id="" ;;
      *) _id="$_stem" ;;
    esac
  fi

  if [ "$_status" = "FORBIDDEN_KEY" ]; then
    bridge_log "SECURITY: rejected request $_base with forbidden command key"
    write_response "$_id" "rejected" "false" '"error":"forbidden_key"'
    return 1
  fi
  if [ "$_status" != "OK" ]; then
    bridge_log "rejected malformed request $_base ($_status)"
    write_response "$_id" "rejected" "false" '"error":"malformed_request"'
    return 1
  fi

  case "$_action" in
    reload_kiosk)
      handle_reload_kiosk "$_id"
      ;;
    kiosk_recover)
      handle_kiosk_recover "$_id"
      ;;
    restart_chroot)
      handle_restart_chroot "$_id"
      ;;
    guard_toggle)
      handle_guard_toggle "$_id" "$_val"
      ;;
    persist_decode)
      handle_persist_decode "$_id"
      ;;
    ptt_start)
      handle_ptt_start "$_id" "$_fname"
      ;;
    ptt_stop)
      handle_ptt_stop "$_id"
      ;;
    *)
      bridge_log "SECURITY: rejected unknown action '$_action' in $_base"
      write_response "$_id" "$_action" "false" '"error":"unknown_action"'
      return 1
      ;;
  esac
}

process_pending_requests() {
  for _req in "$REQ_DIR"/*.json; do
    [ -e "$_req" ] || [ -L "$_req" ] || continue
    process_request_file "$_req"
  done
}

cleanup_stale_responses() {
  _now=$(now_epoch)
  for _rf in "$RESP_DIR"/*.json; do
    [ -f "$_rf" ] || continue
    _mtime=$(stat -c '%Y' "$_rf" 2>/dev/null || stat -f '%m' "$_rf" 2>/dev/null || echo "$_now")
    case "$_mtime" in
      ''|*[!0-9]*) continue ;;
    esac
    if [ $((_now - _mtime)) -gt "$RESP_TTL_S" ]; then
      rm -f "$_rf"
    fi
  done
}

main_loop() {
  init_bridge_dirs || exit 1
  bridge_log "started pid=$$ bridge_dir=$BRIDGE_DIR"
  write_bridge_status

  _cycle=0
  while true; do
    _now=$(now_epoch)

    process_pending_requests
    check_ptt_timeout

    if [ $((_now - LAST_WIFI_TS)) -ge "$WIFI_POLL_S" ]; then
      poll_wifi_snapshot
      LAST_WIFI_TS=$(now_epoch)
    fi

    if [ $((_now - LAST_LOC_TS)) -ge "$LOCATION_POLL_S" ]; then
      poll_location_snapshot
      LAST_LOC_TS=$(now_epoch)
    fi

    write_bridge_status

    _cycle=$((_cycle + 1))
    if [ $((_cycle % 60)) -eq 0 ]; then
      cleanup_stale_responses
    fi

    sleep "$LOOP_SLEEP_S"
  done
}

if [ "${HOST_BRIDGE_LIB_ONLY:-0}" != "1" ]; then
  main_loop
fi
