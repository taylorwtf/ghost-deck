#!/bin/sh
# POSIX shell unit tests for boot/10-a506-zap-pil.sh, boot/99-deck.sh PIL status
# logging, and boot/flash-modem.sh offline manifest / adb verification.
set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)

PASS=0
FAIL=0

TMPDIR_ROOT=$(mktemp -d "${TMPDIR:-/tmp}/a506_zap_pil_test.XXXXXX") || {
  printf 'FAIL: could not create temp dir\n' >&2
  exit 1
}
trap 'rm -rf "$TMPDIR_ROOT"' EXIT INT TERM

CURRENT_UID=$(id -u)
CURRENT_GID=$(id -g)

assert_pass() {
  _ap_name="$1"
  shift
  if "$@"; then
    PASS=$((PASS + 1))
    printf 'PASS: %s\n' "$_ap_name"
  else
    FAIL=$((FAIL + 1))
    printf 'FAIL: %s (expected pass, got failure; PIL_ERR=%s FLASH_ERR=%s)\n' \
      "$_ap_name" "${PIL_ERR:-<none>}" "${FLASH_ERR:-<none>}" >&2
  fi
}

assert_fail() {
  _af_name="$1"
  shift
  if "$@"; then
    FAIL=$((FAIL + 1))
    printf 'FAIL: %s (expected failure, but passed)\n' "$_af_name" >&2
  else
    PASS=$((PASS + 1))
    printf 'PASS: %s (rejected: %s)\n' "$_af_name" "${PIL_ERR:-${FLASH_ERR:-<none>}}"
  fi
}

assert_eq() {
  _ae_name="$1"
  _ae_expected="$2"
  _ae_actual="$3"
  if [ "$_ae_expected" = "$_ae_actual" ]; then
    PASS=$((PASS + 1))
    printf 'PASS: %s\n' "$_ae_name"
  else
    FAIL=$((FAIL + 1))
    printf 'FAIL: %s (expected "%s", got "%s")\n' "$_ae_name" "$_ae_expected" "$_ae_actual" >&2
  fi
}

assert_file_contains() {
  _afc_name="$1"
  _afc_file="$2"
  _afc_needle="$3"
  if [ -f "$_afc_file" ] && grep -F -q -- "$_afc_needle" "$_afc_file"; then
    PASS=$((PASS + 1))
    printf 'PASS: %s\n' "$_afc_name"
  else
    FAIL=$((FAIL + 1))
    printf 'FAIL: %s (expected %s to contain "%s")\n' "$_afc_name" "$_afc_file" "$_afc_needle" >&2
  fi
}

assert_str_contains() {
  _asc_name="$1"
  _asc_haystack="$2"
  _asc_needle="$3"
  case "$_asc_haystack" in
    *"$_asc_needle"*)
      PASS=$((PASS + 1))
      printf 'PASS: %s\n' "$_asc_name"
      ;;
    *)
      FAIL=$((FAIL + 1))
      printf 'FAIL: %s (expected "%s" to contain "%s")\n' "$_asc_name" "$_asc_haystack" "$_asc_needle" >&2
      ;;
  esac
}

# --- Source boot/10-a506-zap-pil.sh with LIB_ONLY=1 ---
LIB_ONLY=1
# shellcheck source=../boot/10-a506-zap-pil.sh
. "$REPO_ROOT/boot/10-a506-zap-pil.sh"

# Mock binaries directory
MOCK_BIN="$TMPDIR_ROOT/mock_bin"
mkdir -p "$MOCK_BIN"
MOUNT_LOG="$TMPDIR_ROOT/mount.log"
RESTORECON_LOG="$TMPDIR_ROOT/restorecon.log"
CHOWN_LOG="$TMPDIR_ROOT/chown.log"
SYNC_LOG="$TMPDIR_ROOT/sync.log"
OP_LOG="$TMPDIR_ROOT/ops.log"
MOCK_MOUNT_FAIL_MODE=""

write_mock_mount() {
  _mm_fail="${1:-}"
  cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$MOUNT_LOG"
printf 'mount %s\n' "\$*" >> "$OP_LOG"
case "\$*" in
  *"remount,$_mm_fail"*)
    if [ -n "$_mm_fail" ]; then
      exit 1
    fi
    ;;
esac
exit 0
EOF
  chmod 755 "$MOCK_BIN/mount"
}

write_mock_sync() {
  _ms_fail="${1:-}"
  cat > "$MOCK_BIN/sync" <<EOF
#!/bin/sh
printf 'sync\n' >> "$SYNC_LOG"
printf 'sync\n' >> "$OP_LOG"
if [ -n "$_ms_fail" ]; then
  exit 1
fi
exit 0
EOF
  chmod 755 "$MOCK_BIN/sync"
}

cat > "$MOCK_BIN/restorecon" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$RESTORECON_LOG"
exit 0
EOF
chmod 755 "$MOCK_BIN/restorecon"

cat > "$MOCK_BIN/chown" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$CHOWN_LOG"
exit 0
EOF
chmod 755 "$MOCK_BIN/chown"

# Helper to build a fresh mocked environment for each test case.
setup_case_env() {
  _sc_name="$1"
  _sc_root="$TMPDIR_ROOT/case_$_sc_name"
  rm -rf "$_sc_root"
  mkdir -p "$_sc_root/stage" "$_sc_root/firmware/image" "$_sc_root/vendor/firmware"
  chmod 700 "$_sc_root/stage"
  chmod 755 "$_sc_root/firmware" "$_sc_root/firmware/image" "$_sc_root/vendor" "$_sc_root/vendor/firmware"

  PIL_STAGE_DIR="$_sc_root/stage"
  PIL_MANIFEST_FILE="$PIL_STAGE_DIR/a506_zap.sha256"
  PIL_FIRMWARE_MOUNT="$_sc_root/firmware"
  PIL_FIRMWARE_IMAGE_DIR="$_sc_root/firmware/image"
  PIL_VENDOR_FIRMWARE_DIR="$_sc_root/vendor/firmware"
  PIL_STATUS_FILE="$PIL_STAGE_DIR/pil_status"
  PIL_BOOT_LOG="$PIL_STAGE_DIR/pil_guard.log"
  PIL_BOOT_LOG_MAX_BYTES=524288
  PIL_BOOT_LOG_MAX_BACKUPS=3
  PIL_KMSG_PATH="$_sc_root/kmsg"
  PIL_EXPECTED_UID="$CURRENT_UID"
  PIL_TARGET_OWNER="0:0"
  PIL_PROC_MOUNTS="$_sc_root/proc_mounts"
  PIL_MOUNT_BIN="$MOCK_BIN/mount"
  PIL_CHMOD_BIN="chmod"
  PIL_CHOWN_BIN="$MOCK_BIN/chown"
  PIL_MV_BIN="mv"
  PIL_RESTORECON_BIN="$MOCK_BIN/restorecon"
  PIL_SYNC_BIN="$MOCK_BIN/sync"

  : > "$PIL_PROC_MOUNTS"
  : > "$PIL_KMSG_PATH"
  : > "$MOUNT_LOG"
  : > "$RESTORECON_LOG"
  : > "$CHOWN_LOG"
  : > "$SYNC_LOG"
  : > "$OP_LOG"
  write_mock_mount ""
  write_mock_sync ""

  # Create verified msm-variant staged files + manifest
  printf 'MSM-MDT-HEADER-V1\n' > "$PIL_STAGE_DIR/a506_zap.mdt"
  printf 'MSM-B00-PAYLOAD-V1\n' > "$PIL_STAGE_DIR/a506_zap.b00"
  printf 'MSM-B01-PAYLOAD-V1\n' > "$PIL_STAGE_DIR/a506_zap.b01"
  printf 'MSM-B02-PAYLOAD-V1\n' > "$PIL_STAGE_DIR/a506_zap.b02"
  chmod 644 "$PIL_STAGE_DIR/a506_zap.mdt" "$PIL_STAGE_DIR/a506_zap.b00" \
            "$PIL_STAGE_DIR/a506_zap.b01" "$PIL_STAGE_DIR/a506_zap.b02"

  : > "$PIL_MANIFEST_FILE"
  for _sc_seg in $PIL_SEGMENTS; do
    _sc_h=$(pil_sha256_file "$PIL_STAGE_DIR/$_sc_seg")
    printf '%s  %s\n' "$_sc_h" "$_sc_seg" >> "$PIL_MANIFEST_FILE"
  done
  chmod 644 "$PIL_MANIFEST_FILE"
}

copy_valid_to_firmware_image() {
  for _cv_seg in $PIL_SEGMENTS; do
    cp "$PIL_STAGE_DIR/$_cv_seg" "$PIL_FIRMWARE_IMAGE_DIR/$_cv_seg"
    chmod 644 "$PIL_FIRMWARE_IMAGE_DIR/$_cv_seg"
  done
}

# ============================================================================
# 1. Healthy firmware: passes read-only without remounting /firmware
# ============================================================================
setup_case_env "healthy"
copy_valid_to_firmware_image
assert_pass "healthy /firmware/image passes pil_guard_run" pil_guard_run
assert_eq "healthy status is OK_HEALTHY" "OK_HEALTHY" "$PIL_LAST_STATUS"
assert_eq "healthy path performs zero mount calls" "0" "$(wc -l < "$MOUNT_LOG" | tr -d ' ')"
assert_eq "healthy path performs zero sync calls" "0" "$(wc -l < "$SYNC_LOG" | tr -d ' ')"
assert_file_contains "healthy path logs to kmsg" "$PIL_KMSG_PATH" "OK_HEALTHY"
assert_file_contains "healthy path logs to boot log" "$PIL_BOOT_LOG" "OK_HEALTHY"

# ============================================================================
# 2. Missing segments: restores atomically, sets 0644 + chown 0:0 + restorecon, remounts rw->ro
# ============================================================================
setup_case_env "missing"
cp "$PIL_STAGE_DIR/a506_zap.mdt" "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.mdt"
# b00, b01, b02 are missing
assert_pass "missing segments trigger successful restore" pil_guard_run
assert_eq "missing restore status is OK_RESTORED" "OK_RESTORED" "$PIL_LAST_STATUS"
assert_eq "missing restore performs exactly 2 mount calls (rw then ro)" "2" "$(wc -l < "$MOUNT_LOG" | tr -d ' ')"
assert_eq "missing restore performs exactly 1 sync call" "1" "$(wc -l < "$SYNC_LOG" | tr -d ' ')"
assert_eq "op 1 is remount,rw" "mount -o remount,rw $PIL_FIRMWARE_MOUNT" "$(sed -n '1p' "$OP_LOG")"
assert_eq "op 2 is sync between remount,rw and remount,ro" "sync" "$(sed -n '2p' "$OP_LOG")"
assert_eq "op 3 is remount,ro" "mount -o remount,ro $PIL_FIRMWARE_MOUNT" "$(sed -n '3p' "$OP_LOG")"
assert_file_contains "mount called with remount,rw" "$MOUNT_LOG" "-o remount,rw $PIL_FIRMWARE_MOUNT"
assert_file_contains "mount called with remount,ro" "$MOUNT_LOG" "-o remount,ro $PIL_FIRMWARE_MOUNT"
assert_eq "chown called for all 4 segments" "4" "$(wc -l < "$CHOWN_LOG" | tr -d ' ')"
assert_file_contains "chown enforces 0:0 ownership" "$CHOWN_LOG" "0:0 "
assert_eq "restorecon called for all 4 segments" "4" "$(wc -l < "$RESTORECON_LOG" | tr -d ' ')"
assert_eq "restored a506_zap.b02 has mode 644" "644" "$(pil_get_mode "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.b02")"
assert_pass "post-restore /firmware/image passes pil_check_dir" pil_check_dir "$PIL_FIRMWARE_IMAGE_DIR" "$PIL_MANIFEST_FILE"
assert_file_contains "restore logged to kmsg" "$PIL_KMSG_PATH" "OK_RESTORED"

# ============================================================================
# 3. Mismatched hashes (modem reflash): restores verified msm-variant copy
# ============================================================================
setup_case_env "mismatched"
copy_valid_to_firmware_image
printf 'WRONG-MODEM-VARIANT-B01\n' > "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.b01"
assert_pass "mismatched /firmware/image segment triggers restore" pil_guard_run
assert_eq "mismatched restore status is OK_RESTORED" "OK_RESTORED" "$PIL_LAST_STATUS"
assert_eq "restored b01 matches staged hash" \
  "$(pil_sha256_file "$PIL_STAGE_DIR/a506_zap.b01")" \
  "$(pil_sha256_file "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.b01")"

# ============================================================================
# 4. Corrupt staged backup: fails closed, never remounts, never overwrites target
# ============================================================================
setup_case_env "corrupt_backup"
printf 'ORIGINAL-TARGET-B00\n' > "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.b00"
printf 'CORRUPTED-STAGED-B00\n' > "$PIL_STAGE_DIR/a506_zap.b00"
assert_fail "corrupt staged backup fails closed" pil_guard_run
assert_eq "corrupt backup performs zero mount calls" "0" "$(wc -l < "$MOUNT_LOG" | tr -d ' ')"
assert_file_contains "corrupt backup leaves target file untouched" "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.b00" "ORIGINAL-TARGET-B00"
assert_str_contains "corrupt backup error mentions hash mismatch" "$PIL_ERR" "hash mismatch"

# ============================================================================
# 5. Untrusted staging dir / manifest (world-writable, wrong UID, placeholder manifest)
# ============================================================================
setup_case_env "untrusted_stage_mode"
chmod 777 "$PIL_STAGE_DIR"
assert_fail "world-writable staging dir fails closed" pil_guard_run
assert_eq "untrusted stage dir performs zero mount calls" "0" "$(wc -l < "$MOUNT_LOG" | tr -d ' ')"
chmod 700 "$PIL_STAGE_DIR"

if [ "$CURRENT_UID" != "0" ]; then
  setup_case_env "untrusted_uid"
  PIL_EXPECTED_UID=0
  assert_fail "non-root staging dir rejected when PIL_EXPECTED_UID=0" pil_guard_run
  assert_eq "wrong UID performs zero mount calls" "0" "$(wc -l < "$MOUNT_LOG" | tr -d ' ')"
fi

setup_case_env "template_manifest"
cp "$REPO_ROOT/boot/a506_zap.sha256.template" "$PIL_MANIFEST_FILE"
chmod 644 "$PIL_MANIFEST_FILE"
assert_fail "placeholder template manifest is rejected" pil_guard_run
assert_eq "placeholder manifest performs zero mount calls" "0" "$(wc -l < "$MOUNT_LOG" | tr -d ' ')"

# ============================================================================
# 6. Symlink rejection (target dir, target file, staged file, /vendor/firmware)
# ============================================================================
setup_case_env "symlink_target_file"
copy_valid_to_firmware_image
rm -f "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.mdt"
DECOY_FILE="$TMPDIR_ROOT/decoy_mdt"
printf 'DO-NOT-OVERWRITE\n' > "$DECOY_FILE"
ln -s "$DECOY_FILE" "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.mdt"
assert_fail "symlinked target firmware file is rejected" pil_guard_run
assert_eq "symlinked target file performs zero mount calls" "0" "$(wc -l < "$MOUNT_LOG" | tr -d ' ')"
assert_file_contains "decoy symlink target was not overwritten" "$DECOY_FILE" "DO-NOT-OVERWRITE"

setup_case_env "symlink_target_dir"
REAL_IMG="$TMPDIR_ROOT/real_img_dir"
mkdir -p "$REAL_IMG"
rm -rf "$PIL_FIRMWARE_IMAGE_DIR"
ln -s "$REAL_IMG" "$PIL_FIRMWARE_IMAGE_DIR"
assert_fail "symlinked /firmware/image dir is rejected" pil_guard_run
assert_eq "symlinked target dir performs zero mount calls" "0" "$(wc -l < "$MOUNT_LOG" | tr -d ' ')"

setup_case_env "symlink_staged_file"
rm -f "$PIL_STAGE_DIR/a506_zap.b02"
ln -s "$PIL_STAGE_DIR/a506_zap.b01" "$PIL_STAGE_DIR/a506_zap.b02"
assert_fail "symlinked staged backup file is rejected" pil_guard_run
assert_eq "symlinked staged file performs zero mount calls" "0" "$(wc -l < "$MOUNT_LOG" | tr -d ' ')"

setup_case_env "vendor_symlink"
copy_valid_to_firmware_image
ln -s "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.mdt" "$PIL_VENDOR_FIRMWARE_DIR/a506_zap.mdt"
assert_fail "symlinked segment in /vendor/firmware is rejected" pil_guard_run
assert_eq "vendor symlink performs zero mount calls" "0" "$(wc -l < "$MOUNT_LOG" | tr -d ' ')"

setup_case_env "vendor_mismatch"
copy_valid_to_firmware_image
printf 'STALE-VENDOR-SHADOW\n' > "$PIL_VENDOR_FIRMWARE_DIR/a506_zap.mdt"
assert_fail "mismatched shadowing segment in /vendor/firmware is detected" pil_guard_run
assert_eq "vendor mismatch status is FAIL_VENDOR_MISMATCH" "FAIL_VENDOR_MISMATCH" "$PIL_LAST_STATUS"

# ============================================================================
# 7. Remount failure (rw fails -> fail-closed; ro fails -> reports error)
# ============================================================================
setup_case_env "remount_rw_fail"
write_mock_mount "rw"
assert_fail "remount rw failure aborts restore" pil_guard_run
assert_eq "remount rw failure leaves /firmware/image empty" "0" "$(ls -1 "$PIL_FIRMWARE_IMAGE_DIR" | wc -l | tr -d ' ')"
assert_str_contains "remount rw error mentions remount" "$PIL_ERR" "remount"

setup_case_env "remount_ro_fail"
write_mock_mount "ro"
assert_fail "remount ro failure reports error" pil_guard_run
assert_str_contains "remount ro error mentions ro" "$PIL_ERR" "as ro"

# ============================================================================
# 7b. Sync failure/unavailable still remounts /firmware read-only
# ============================================================================
setup_case_env "sync_fail"
write_mock_sync "fail"
assert_pass "restore succeeds and remounts ro even if sync fails" pil_guard_run
assert_eq "sync failure still performs 2 mount calls (rw then ro)" "2" "$(wc -l < "$MOUNT_LOG" | tr -d ' ')"
assert_eq "sync failure op 2 is sync" "sync" "$(sed -n '2p' "$OP_LOG")"
assert_eq "sync failure op 3 is remount,ro" "mount -o remount,ro $PIL_FIRMWARE_MOUNT" "$(sed -n '3p' "$OP_LOG")"

setup_case_env "sync_missing"
PIL_SYNC_BIN="$MOCK_BIN/nonexistent_sync_bin"
assert_pass "restore succeeds and remounts ro when sync binary is missing" pil_guard_run
assert_eq "missing sync binary still performs remount,ro" "mount -o remount,ro $PIL_FIRMWARE_MOUNT" "$(sed -n '2p' "$OP_LOG")"

# ============================================================================
# 7c. Boot log rotation, symlink rejection, and read-only kmsg guard
# ============================================================================
setup_case_env "log_rotation"
PIL_BOOT_LOG_MAX_BYTES=64
PIL_BOOT_LOG_MAX_BACKUPS=2
pil_log "ROTATE-ENTRY-ONE-PADDING-0123456789abcdef0123456789abcdef"
pil_log "ROTATE-ENTRY-TWO-PADDING-0123456789abcdef0123456789abcdef"
pil_log "ROTATE-ENTRY-THREE-NEWEST"
assert_file_contains "active pil_guard.log contains newest entry after rotation" "$PIL_BOOT_LOG" "ROTATE-ENTRY-THREE-NEWEST"
assert_file_contains "backup .1 contains previous entry after rotation" "${PIL_BOOT_LOG}.1" "ROTATE-ENTRY-TWO-PADDING"
assert_file_contains "backup .2 contains oldest retained entry after rotation" "${PIL_BOOT_LOG}.2" "ROTATE-ENTRY-ONE-PADDING"
assert_eq "backup .1 has mode 600" "600" "$(pil_get_mode "${PIL_BOOT_LOG}.1")"
assert_eq "backup .3 is not created beyond max backups" "0" "$([ -e "${PIL_BOOT_LOG}.3" ] && echo 1 || echo 0)"

setup_case_env "log_symlink"
PIL_BOOT_LOG_MAX_BYTES=16
DECOY_LOG="$TMPDIR_ROOT/decoy_pil.log"
printf 'DECOY-LOG-ORIGINAL-CONTENT-0123456789\n' > "$DECOY_LOG"
ln -s "$DECOY_LOG" "$PIL_BOOT_LOG"
pil_log "SHOULD-NOT-FOLLOW-LOG-SYMLINK"
pil_rotate_log "$PIL_BOOT_LOG" 16 2
assert_eq "symlinked pil_guard.log decoy is untouched" "DECOY-LOG-ORIGINAL-CONTENT-0123456789" "$(cat "$DECOY_LOG")"
assert_eq "symlinked pil_guard.log creates no .1 backup" "0" "$([ -e "${PIL_BOOT_LOG}.1" ] && echo 1 || echo 0)"

setup_case_env "log_backup_symlink"
PIL_BOOT_LOG_MAX_BYTES=32
PIL_BOOT_LOG_MAX_BACKUPS=2
DECOY_BAK="$TMPDIR_ROOT/decoy_pil_bak.log"
printf 'DECOY-BACKUP-ORIGINAL\n' > "$DECOY_BAK"
printf 'OVERSIZED-LOG-CONTENT-EXCEEDING-32-BYTES-THRESHOLD\n' > "$PIL_BOOT_LOG"
ln -s "$DECOY_BAK" "${PIL_BOOT_LOG}.1"
assert_fail "pil_rotate_log returns non-zero when backup .1 is a symlink" pil_rotate_log "$PIL_BOOT_LOG" 32 2
assert_file_contains "symlinked backup .1 preserves prior active log content" "$PIL_BOOT_LOG" "OVERSIZED-LOG-CONTENT-EXCEEDING-32-BYTES-THRESHOLD"
assert_eq "symlinked backup .1 leaves no rotate lock dir" "0" "$([ -e "${PIL_BOOT_LOG}.rotate.lock" ] && echo 1 || echo 0)"
pil_log "POST-SYMLINK-BACKUP-ENTRY"
assert_eq "symlinked backup .1 decoy target is untouched" "DECOY-BACKUP-ORIGINAL" "$(cat "$DECOY_BAK")"
assert_eq "symlinked backup .1 remains a symlink" "1" "$([ -L "${PIL_BOOT_LOG}.1" ] && echo 1 || echo 0)"
assert_file_contains "prior active log entry survives after pil_log with symlinked .1" "$PIL_BOOT_LOG" "OVERSIZED-LOG-CONTENT-EXCEEDING-32-BYTES-THRESHOLD"
assert_file_contains "active pil_guard.log still receives new entry" "$PIL_BOOT_LOG" "POST-SYMLINK-BACKUP-ENTRY"

setup_case_env "log_cp_failure"
PIL_BOOT_LOG_MAX_BYTES=32
PIL_BOOT_LOG_MAX_BACKUPS=2
printf 'PRIOR-ACTIVE-LOG-CONTENT-EXCEEDING-32-BYTES-THRESHOLD\n' > "$PIL_BOOT_LOG"
printf 'EXISTING-BACKUP-ONE-CONTENT\n' > "${PIL_BOOT_LOG}.1"
chmod 600 "$PIL_BOOT_LOG" "${PIL_BOOT_LOG}.1"
MOCK_CP_FAIL_BIN="$TMPDIR_ROOT/mock_cp_fail_bin"
mkdir -p "$MOCK_CP_FAIL_BIN"
cat > "$MOCK_CP_FAIL_BIN/cp" <<'EOF'
#!/bin/sh
exit 1
EOF
chmod 755 "$MOCK_CP_FAIL_BIN/cp"
_saved_path_cp="$PATH"
PATH="$MOCK_CP_FAIL_BIN:$_saved_path_cp"
assert_fail "pil_rotate_log returns non-zero when cp fails" pil_rotate_log "$PIL_BOOT_LOG" 32 2
assert_file_contains "cp failure preserves prior active log content" "$PIL_BOOT_LOG" "PRIOR-ACTIVE-LOG-CONTENT-EXCEEDING-32-BYTES-THRESHOLD"
assert_file_contains "cp failure preserves existing .1 backup without shifting" "${PIL_BOOT_LOG}.1" "EXISTING-BACKUP-ONE-CONTENT"
assert_eq "cp failure does not create .2 backup" "0" "$([ -e "${PIL_BOOT_LOG}.2" ] && echo 1 || echo 0)"
assert_eq "cp failure cleans up temp file" "0" "$([ -e "${PIL_BOOT_LOG}.1.tmp.$$" ] && echo 1 || echo 0)"
assert_eq "cp failure releases rotate lock dir" "0" "$([ -e "${PIL_BOOT_LOG}.rotate.lock" ] && echo 1 || echo 0)"
pil_log "POST-CP-FAILURE-ENTRY"
PATH="$_saved_path_cp"
assert_file_contains "pil_log retains prior active log content on cp failure" "$PIL_BOOT_LOG" "PRIOR-ACTIVE-LOG-CONTENT-EXCEEDING-32-BYTES-THRESHOLD"
assert_file_contains "pil_log still appends new entry when rotation cp fails" "$PIL_BOOT_LOG" "POST-CP-FAILURE-ENTRY"

setup_case_env "log_tmp_symlink"
PIL_BOOT_LOG_MAX_BYTES=32
PIL_BOOT_LOG_MAX_BACKUPS=2
DECOY_TMP="$TMPDIR_ROOT/decoy_pil_tmp.log"
printf 'DECOY-TMP-ORIGINAL\n' > "$DECOY_TMP"
printf 'TMP-SYMLINK-ACTIVE-LOG-EXCEEDING-32-BYTES-THRESHOLD\n' > "$PIL_BOOT_LOG"
ln -s "$DECOY_TMP" "${PIL_BOOT_LOG}.1.tmp.$$"
assert_fail "pil_rotate_log rejects symlinked .1.tmp.$$ file" pil_rotate_log "$PIL_BOOT_LOG" 32 2
assert_eq "symlinked .1.tmp.$$ decoy is untouched" "DECOY-TMP-ORIGINAL" "$(cat "$DECOY_TMP")"
assert_file_contains "symlinked .1.tmp.$$ preserves active log" "$PIL_BOOT_LOG" "TMP-SYMLINK-ACTIVE-LOG-EXCEEDING-32-BYTES-THRESHOLD"
assert_eq "symlinked .1.tmp.$$ releases rotate lock dir" "0" "$([ -e "${PIL_BOOT_LOG}.rotate.lock" ] && echo 1 || echo 0)"

setup_case_env "log_stale_lock"
PIL_BOOT_LOG_MAX_BYTES=32
PIL_BOOT_LOG_MAX_BACKUPS=2
printf 'STALE-LOCK-LOG-CONTENT-EXCEEDING-32-BYTES-THRESHOLD\n' > "$PIL_BOOT_LOG"
chmod 600 "$PIL_BOOT_LOG"
mkdir -p "${PIL_BOOT_LOG}.rotate.lock"
chmod 700 "${PIL_BOOT_LOG}.rotate.lock"
printf '999999 1000000000\n' > "${PIL_BOOT_LOG}.rotate.lock/owner"
assert_pass "pil_rotate_log reclaims stale lock and completes rotation" pil_rotate_log "$PIL_BOOT_LOG" 32 2 10 2
assert_file_contains "stale lock recovery rotates content to .1" "${PIL_BOOT_LOG}.1" "STALE-LOCK-LOG-CONTENT-EXCEEDING-32-BYTES-THRESHOLD"
assert_eq "stale lock recovery creates .1 with mode 600" "600" "$(pil_get_mode "${PIL_BOOT_LOG}.1")"
assert_eq "stale lock recovery truncates active log" "0" "$(pil_get_size "$PIL_BOOT_LOG")"
assert_eq "stale lock recovery removes rotate lock dir" "0" "$([ -e "${PIL_BOOT_LOG}.rotate.lock" ] && echo 1 || echo 0)"

setup_case_env "log_umask_022_mode_600"
_saved_umask=$(umask)
umask 022
pil_log "UMASK-022-MODE-600-ENTRY"
pil_write_status "OK_HEALTHY" "umask-022-check"
umask "$_saved_umask"
assert_eq "newly created pil_guard.log gets mode 600 under umask 022" "600" "$(pil_get_mode "$PIL_BOOT_LOG")"
assert_eq "pil_status stays mode 644 under umask 022" "644" "$(pil_get_mode "$PIL_STATUS_FILE")"

setup_case_env "log_untrusted_existing"
printf 'WORLD-WRITABLE-LOG-SENTINEL\n' > "$PIL_BOOT_LOG"
chmod 666 "$PIL_BOOT_LOG"
pil_log "UNTRUSTED-MODE-666-EVENT"
assert_eq "pil_log rejects mode 666 existing boot log" "WORLD-WRITABLE-LOG-SENTINEL" "$(cat "$PIL_BOOT_LOG")"
assert_file_contains "pil_log still emits to kmsg when boot log is mode 666" "$PIL_KMSG_PATH" "UNTRUSTED-MODE-666-EVENT"
chmod 600 "$PIL_BOOT_LOG"

setup_case_env "log_untrusted_uid"
printf 'WRONG-UID-LOG-SENTINEL\n' > "$PIL_BOOT_LOG"
chmod 600 "$PIL_BOOT_LOG"
PIL_EXPECTED_UID=$((CURRENT_UID + 1))
pil_log "UNTRUSTED-UID-EVENT"
assert_eq "pil_log rejects wrong-UID existing boot log" "WRONG-UID-LOG-SENTINEL" "$(cat "$PIL_BOOT_LOG")"
assert_file_contains "pil_log still emits to kmsg when boot log has wrong UID" "$PIL_KMSG_PATH" "UNTRUSTED-UID-EVENT"

setup_case_env "log_non_regular"
mkdir -p "$PIL_BOOT_LOG"
chmod 700 "$PIL_BOOT_LOG"
pil_log "NON-REGULAR-LOG-EVENT"
assert_eq "pil_log leaves non-regular boot log directory untouched" "1" "$([ -d "$PIL_BOOT_LOG" ] && echo 1 || echo 0)"
assert_file_contains "pil_log still emits to kmsg when boot log is a directory" "$PIL_KMSG_PATH" "NON-REGULAR-LOG-EVENT"

setup_case_env "status_untrusted_existing"
printf 'status=ORIGINAL detail=mode666\n' > "$PIL_STATUS_FILE"
chmod 666 "$PIL_STATUS_FILE"
pil_write_status "OK_HEALTHY" "should-not-overwrite-666"
assert_eq "pil_write_status still sets PIL_LAST_STATUS when status file is untrusted" "OK_HEALTHY" "$PIL_LAST_STATUS"
assert_eq "pil_write_status rejects mode 666 existing status file" "status=ORIGINAL detail=mode666" "$(cat "$PIL_STATUS_FILE")"
chmod 644 "$PIL_STATUS_FILE"

PIL_EXPECTED_UID=$((CURRENT_UID + 1))
pil_write_status "FAIL_RESTORE" "should-not-overwrite-uid"
assert_eq "pil_write_status rejects wrong-UID existing status file" "status=ORIGINAL detail=mode666" "$(cat "$PIL_STATUS_FILE")"

setup_case_env "status_tmp_symlink"
printf 'status=ORIGINAL detail=before-tmp-symlink\n' > "$PIL_STATUS_FILE"
chmod 644 "$PIL_STATUS_FILE"
DECOY_STATUS_TMP="$TMPDIR_ROOT/decoy_status_tmp"
printf 'DECOY-STATUS-TMP-ORIGINAL\n' > "$DECOY_STATUS_TMP"
ln -s "$DECOY_STATUS_TMP" "${PIL_STATUS_FILE}.tmp.$$"
pil_write_status "OK_RESTORED" "should-not-follow-tmp-symlink"
assert_eq "symlinked status temp decoy is untouched" "DECOY-STATUS-TMP-ORIGINAL" "$(cat "$DECOY_STATUS_TMP")"
assert_eq "symlinked status temp path remains a symlink" "1" "$([ -L "${PIL_STATUS_FILE}.tmp.$$" ] && echo 1 || echo 0)"
assert_eq "status file is unchanged when status temp path is a symlink" "status=ORIGINAL detail=before-tmp-symlink" "$(cat "$PIL_STATUS_FILE")"

setup_case_env "verify_trusted_target"
assert_pass "pil_verify_trusted_target allows missing file in trusted dir" pil_verify_trusted_target "$PIL_STAGE_DIR/missing_target" "$CURRENT_UID"
printf 'ok\n' > "$PIL_STAGE_DIR/safe_target"
chmod 600 "$PIL_STAGE_DIR/safe_target"
assert_pass "pil_verify_trusted_target accepts mode 600 regular file" pil_verify_trusted_target "$PIL_STAGE_DIR/safe_target" "$CURRENT_UID"
ln -s "$PIL_STAGE_DIR/nonexistent_dest" "$PIL_STAGE_DIR/dangling_target"
assert_fail "pil_verify_trusted_target rejects dangling symlink" pil_verify_trusted_target "$PIL_STAGE_DIR/dangling_target" "$CURRENT_UID"
chmod 664 "$PIL_STAGE_DIR/safe_target"
assert_fail "pil_verify_trusted_target rejects group-writable file" pil_verify_trusted_target "$PIL_STAGE_DIR/safe_target" "$CURRENT_UID"
chmod 600 "$PIL_STAGE_DIR/safe_target"
assert_fail "pil_verify_trusted_target rejects wrong UID" pil_verify_trusted_target "$PIL_STAGE_DIR/safe_target" "$((CURRENT_UID + 1))"

setup_case_env "readonly_kmsg"
printf 'READONLY-KMSG-SENTINEL\n' > "$PIL_KMSG_PATH"
chmod 444 "$PIL_KMSG_PATH"
assert_pass "pil_kmsg skips read-only kmsg cleanly" pil_kmsg "SHOULD-NOT-WRITE-KMSG"
assert_eq "read-only kmsg file remains unmodified" "READONLY-KMSG-SENTINEL" "$(cat "$PIL_KMSG_PATH")"
chmod 644 "$PIL_KMSG_PATH"

# ============================================================================
# 8. Secondary check in boot/99-deck.sh logs PIL status to host log and kmsg
# ============================================================================
DECK_BOOT_LIB_ONLY=1
# shellcheck source=../boot/99-deck.sh
. "$REPO_ROOT/boot/99-deck.sh"

DECK_TEST_ROOT="$TMPDIR_ROOT/deck_99_test"
mkdir -p "$DECK_TEST_ROOT/chroot/root/deck/logs" "$DECK_TEST_ROOT/stage" "$DECK_TEST_ROOT/fw_img"
chmod 755 "$DECK_TEST_ROOT/chroot" "$DECK_TEST_ROOT/fw_img"
chmod 700 "$DECK_TEST_ROOT/chroot/root" "$DECK_TEST_ROOT/chroot/root/deck" \
          "$DECK_TEST_ROOT/chroot/root/deck/logs" "$DECK_TEST_ROOT/stage"

CH="$DECK_TEST_ROOT/chroot"
DECK_DIR="$CH/root/deck"
LOG_DIR="$DECK_DIR/logs"
HOST_LOG="$LOG_DIR/deck.log"
KMSG="$DECK_TEST_ROOT/kmsg"
PIL_STATUS_FILE="$DECK_TEST_ROOT/stage/pil_status"
PIL_FIRMWARE_IMAGE_DIR="$DECK_TEST_ROOT/fw_img"
DECK_EXPECTED_UID="$CURRENT_UID"
: > "$KMSG"

printf 'status=OK_RESTORED detail=/firmware/image\n' > "$PIL_STATUS_FILE"
chmod 644 "$PIL_STATUS_FILE"
for _s in a506_zap.mdt a506_zap.b00 a506_zap.b01 a506_zap.b02; do
  printf 'ok\n' > "$PIL_FIRMWARE_IMAGE_DIR/$_s"
done

check_pil_guard_status "$CURRENT_UID"
assert_file_contains "99-deck.sh records PIL status to host deck.log" "$HOST_LOG" "[BOOT][PIL] a506_zap guard: status=OK_RESTORED"
assert_file_contains "99-deck.sh records firmware_image=PRESENT to host deck.log" "$HOST_LOG" "firmware_image=PRESENT"
assert_file_contains "99-deck.sh records PIL status to kmsg" "$KMSG" "[ghost-deck] [BOOT][PIL] a506_zap guard: status=OK_RESTORED"
assert_eq "99-deck.sh writes exactly one [ghost-deck] kmsg line on first PIL check" "1" "$(grep -cF '[ghost-deck] [BOOT][PIL]' "$KMSG")"

rm -f "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.b02"
check_pil_guard_status "$CURRENT_UID"
assert_file_contains "99-deck.sh detects missing segment in firmware_image" "$HOST_LOG" "firmware_image=MISSING(a506_zap.b02)"
assert_eq "99-deck.sh writes exactly one [ghost-deck] kmsg line per PIL check" "2" "$(grep -cF '[ghost-deck] [BOOT][PIL]' "$KMSG")"

# ============================================================================
# 9. Host flash wrapper (boot/flash-modem.sh) tests
# ============================================================================
FLASH_MODEM_LIB_ONLY=1
# shellcheck source=../boot/flash-modem.sh
. "$REPO_ROOT/boot/flash-modem.sh"

setup_case_env "flash_wrapper"
assert_pass "flash-modem validates valid offline manifest" \
  flash_validate_offline_manifest "$PIL_MANIFEST_FILE"
assert_fail "flash-modem rejects placeholder template manifest" \
  flash_validate_offline_manifest "$REPO_ROOT/boot/a506_zap.sha256.template"

FAKE_MODEM_IMG="$TMPDIR_ROOT/modem.img"
printf 'FAKE-MODEM-IMAGE-BYTES\n' > "$FAKE_MODEM_IMG"

# Mock adb returning MISSING_STAGE_DIR -> prints actionable recovery instructions
cat > "$MOCK_BIN/adb" <<'EOF'
#!/bin/sh
echo "MISSING_STAGE_DIR:/data/adb/a506_zap"
exit 12
EOF
chmod 755 "$MOCK_BIN/adb"
ADB_BIN="$MOCK_BIN/adb"

RECOVERY_OUT=$(flash_modem_main --verify-only --manifest "$PIL_MANIFEST_FILE" 2>&1)
RECOVERY_RC=$?
assert_eq "flash-modem --verify-only fails when device stage is absent" "1" "$RECOVERY_RC"
assert_str_contains "flash-modem prints recovery instructions on missing stage" "$RECOVERY_OUT" "[RECOVERY]"
assert_str_contains "flash-modem recovery mentions adb push" "$RECOVERY_OUT" "adb push"

# Mock adb returning STAGE_OK -> passes verification
cat > "$MOCK_BIN/adb" <<'EOF'
#!/bin/sh
echo "STAGE_OK"
exit 0
EOF
chmod 755 "$MOCK_BIN/adb"

OK_OUT=$(flash_modem_main --verify-only --manifest "$PIL_MANIFEST_FILE" 2>&1)
OK_RC=$?
assert_eq "flash-modem --verify-only succeeds when device stage is healthy" "0" "$OK_RC"
assert_str_contains "flash-modem prints verified message" "$OK_OUT" "Verified on-device staged a506_zap bundle"

# Dry-run flash prints offline hash, warning, and fastboot command
DRY_OUT=$(flash_modem_main --dry-run --manifest "$PIL_MANIFEST_FILE" "$FAKE_MODEM_IMG" 2>&1)
DRY_RC=$?
assert_eq "flash-modem --dry-run succeeds" "0" "$DRY_RC"
assert_str_contains "flash-modem --dry-run prints a506_zap warning" "$DRY_OUT" "a506_zap"
assert_str_contains "flash-modem --dry-run prints fastboot flash modem" "$DRY_OUT" "flash modem $FAKE_MODEM_IMG"

# Local adb + su shim executing the real remote verification payload from flash_verify_device_stage
SHIM_BIN="$TMPDIR_ROOT/adb_su_shim_bin"
mkdir -p "$SHIM_BIN"
cat > "$SHIM_BIN/su" <<'EOF'
#!/bin/sh
if [ "${1:-}" = "-c" ]; then
  shift
  exec /bin/sh -c "$1"
fi
exit 1
EOF
chmod 755 "$SHIM_BIN/su"

cat > "$SHIM_BIN/adb" <<EOF
#!/bin/sh
if [ "\${1:-}" = "-s" ]; then
  shift 2
fi
if [ "\${1:-}" = "shell" ]; then
  shift
  PATH="$SHIM_BIN:\$PATH" exec /bin/sh -c "\$1"
fi
exit 1
EOF
chmod 755 "$SHIM_BIN/adb"

_fm_saved_stage_dir="$DEVICE_STAGE_DIR"
_fm_saved_manifest="$DEVICE_MANIFEST_FILE"
_fm_saved_hook="$DEVICE_HOOK_PATH"
_fm_saved_uid="$DEVICE_EXPECTED_UID"
_fm_saved_adb="$ADB_BIN"

setup_remote_stage_fixture() {
  _rf_root="$TMPDIR_ROOT/remote_stage_$1"
  rm -rf "$_rf_root"
  mkdir -p "$_rf_root/post-fs-data.d" "$_rf_root/a506_zap"
  chmod 755 "$_rf_root" "$_rf_root/post-fs-data.d"
  chmod 700 "$_rf_root/a506_zap"
  printf '#!/system/bin/sh\nexit 0\n' > "$_rf_root/post-fs-data.d/10-a506-zap-pil.sh"
  chmod 755 "$_rf_root/post-fs-data.d/10-a506-zap-pil.sh"
  : > "$_rf_root/a506_zap/a506_zap.sha256"
  for _rf_seg in $FLASH_SEGMENTS; do
    printf 'verified-msm-segment-%s\n' "$_rf_seg" > "$_rf_root/a506_zap/$_rf_seg"
    chmod 644 "$_rf_root/a506_zap/$_rf_seg"
    _rf_h=$(pil_sha256_file "$_rf_root/a506_zap/$_rf_seg")
    printf '%s  %s\n' "$_rf_h" "$_rf_seg" >> "$_rf_root/a506_zap/a506_zap.sha256"
  done
  chmod 644 "$_rf_root/a506_zap/a506_zap.sha256"

  DEVICE_STAGE_DIR="$_rf_root/a506_zap"
  DEVICE_MANIFEST_FILE="$_rf_root/a506_zap/a506_zap.sha256"
  DEVICE_HOOK_PATH="$_rf_root/post-fs-data.d/10-a506-zap-pil.sh"
  DEVICE_EXPECTED_UID="$CURRENT_UID"
  ADB_BIN="$SHIM_BIN/adb"
}

# 9a. Valid 4-segment staged bundle passes real remote payload
setup_remote_stage_fixture "valid"
SHIM_OK_OUT=$(flash_modem_main --verify-only --serial "TBX704V" 2>&1)
SHIM_OK_RC=$?
assert_eq "flash-modem remote shim accepts valid 4-segment bundle" "0" "$SHIM_OK_RC"
assert_str_contains "flash-modem remote shim prints verified message" "$SHIM_OK_OUT" "Verified on-device staged a506_zap bundle"

# 9b. Group-writable stage dir (0775) is rejected
setup_remote_stage_fixture "dir_0775"
chmod 775 "$DEVICE_STAGE_DIR"
SHIM_OUT=$(flash_modem_main --verify-only 2>&1)
SHIM_RC=$?
assert_eq "flash-modem remote shim rejects 0775 stage dir" "1" "$SHIM_RC"
assert_str_contains "flash-modem remote shim reports UNTRUSTED_STAGE_DIR for 0775" "$SHIM_OUT" "UNTRUSTED_STAGE_DIR"
assert_str_contains "flash-modem remote shim prints recovery on 0775 stage dir" "$SHIM_OUT" "[RECOVERY]"

# 9c. Group-writable manifest (0664) is rejected
setup_remote_stage_fixture "manifest_0664"
chmod 664 "$DEVICE_MANIFEST_FILE"
SHIM_OUT=$(flash_modem_main --verify-only 2>&1)
SHIM_RC=$?
assert_eq "flash-modem remote shim rejects 0664 manifest" "1" "$SHIM_RC"
assert_str_contains "flash-modem remote shim reports UNTRUSTED_MANIFEST for 0664" "$SHIM_OUT" "UNTRUSTED_MANIFEST"
assert_str_contains "flash-modem remote shim prints recovery on 0664 manifest" "$SHIM_OUT" "[RECOVERY]"

# 9d. Group-writable segment (0664) is rejected
setup_remote_stage_fixture "seg_0664"
chmod 664 "$DEVICE_STAGE_DIR/a506_zap.b01"
SHIM_OUT=$(flash_modem_main --verify-only 2>&1)
SHIM_RC=$?
assert_eq "flash-modem remote shim rejects 0664 segment" "1" "$SHIM_RC"
assert_str_contains "flash-modem remote shim reports UNTRUSTED_SEGMENT for 0664" "$SHIM_OUT" "UNTRUSTED_SEGMENT"
assert_str_contains "flash-modem remote shim prints recovery on 0664 segment" "$SHIM_OUT" "[RECOVERY]"

# 9e. Group-writable hook (0775) and hook parent dir (0775) are rejected
setup_remote_stage_fixture "hook_0775"
chmod 775 "$DEVICE_HOOK_PATH"
SHIM_OUT=$(flash_modem_main --verify-only 2>&1)
SHIM_RC=$?
assert_eq "flash-modem remote shim rejects 0775 hook" "1" "$SHIM_RC"
assert_str_contains "flash-modem remote shim reports UNTRUSTED_HOOK for 0775" "$SHIM_OUT" "UNTRUSTED_HOOK"

setup_remote_stage_fixture "hook_dir_0775"
chmod 775 "$(dirname "$DEVICE_HOOK_PATH")"
SHIM_OUT=$(flash_modem_main --verify-only 2>&1)
SHIM_RC=$?
assert_eq "flash-modem remote shim rejects 0775 hook parent dir" "1" "$SHIM_RC"
assert_str_contains "flash-modem remote shim reports UNTRUSTED_HOOK_DIR for 0775" "$SHIM_OUT" "UNTRUSTED_HOOK_DIR"

# 9f. Wrong uid is rejected
setup_remote_stage_fixture "wrong_uid"
DEVICE_EXPECTED_UID=$((CURRENT_UID + 1))
SHIM_OUT=$(flash_modem_main --verify-only 2>&1)
SHIM_RC=$?
assert_eq "flash-modem remote shim rejects wrong uid" "1" "$SHIM_RC"
assert_str_contains "flash-modem remote shim reports uid mismatch" "$SHIM_OUT" "uid_${CURRENT_UID}_expected_$((CURRENT_UID + 1))"
assert_str_contains "flash-modem remote shim prints recovery on wrong uid" "$SHIM_OUT" "[RECOVERY]"

# 9g. Symlinked hook is rejected
setup_remote_stage_fixture "symlink_hook"
REAL_HOOK="$TMPDIR_ROOT/real_hook_target.sh"
printf '#!/system/bin/sh\nexit 0\n' > "$REAL_HOOK"
chmod 755 "$REAL_HOOK"
rm -f "$DEVICE_HOOK_PATH"
ln -s "$REAL_HOOK" "$DEVICE_HOOK_PATH"
SHIM_OUT=$(flash_modem_main --verify-only 2>&1)
SHIM_RC=$?
assert_eq "flash-modem remote shim rejects symlinked hook" "1" "$SHIM_RC"
assert_str_contains "flash-modem remote shim reports symlink on hook" "$SHIM_OUT" "UNTRUSTED_HOOK:"
assert_str_contains "flash-modem remote shim mentions symlink token" "$SHIM_OUT" ":symlink"

# 9h. Incomplete 1-segment manifest is rejected
setup_remote_stage_fixture "incomplete_manifest"
head -n 1 "$DEVICE_MANIFEST_FILE" > "$DEVICE_MANIFEST_FILE.one"
mv -f "$DEVICE_MANIFEST_FILE.one" "$DEVICE_MANIFEST_FILE"
chmod 644 "$DEVICE_MANIFEST_FILE"
SHIM_OUT=$(flash_modem_main --verify-only 2>&1)
SHIM_RC=$?
assert_eq "flash-modem remote shim rejects 1-segment manifest" "1" "$SHIM_RC"
assert_str_contains "flash-modem remote shim reports MANIFEST_INVALID on incomplete manifest" "$SHIM_OUT" "MANIFEST_INVALID:a506_zap.b00"

# 9i. Corrupted segment is rejected
setup_remote_stage_fixture "corrupted_segment"
printf 'corrupted-payload\n' > "$DEVICE_STAGE_DIR/a506_zap.b02"
chmod 644 "$DEVICE_STAGE_DIR/a506_zap.b02"
SHIM_OUT=$(flash_modem_main --verify-only 2>&1)
SHIM_RC=$?
assert_eq "flash-modem remote shim rejects corrupted segment" "1" "$SHIM_RC"
assert_str_contains "flash-modem remote shim reports MANIFEST_VERIFY_FAILED on corrupted segment" "$SHIM_OUT" "MANIFEST_VERIFY_FAILED:a506_zap.b02"
assert_str_contains "flash-modem remote shim prints recovery on corrupted segment" "$SHIM_OUT" "[RECOVERY]"

# 9j. Shell-unsafe path fails closed without executing injected command
setup_remote_stage_fixture "unsafe_path"
DEVICE_STAGE_DIR="/tmp/bad'path"
SHIM_OUT=$(flash_modem_main --verify-only 2>&1)
SHIM_RC=$?
assert_eq "flash-modem rejects shell-unsafe DEVICE_STAGE_DIR" "1" "$SHIM_RC"
assert_str_contains "flash-modem reports unsafe DEVICE_STAGE_DIR" "$SHIM_OUT" "unsafe DEVICE_STAGE_DIR"

# 9k. Trailing value-taking CLI options exit cleanly with code 2 (no POSIX shift error)
for _opt in --image --manifest --serial; do
  OPT_OUT=$(sh "$REPO_ROOT/boot/flash-modem.sh" "$_opt" 2>&1)
  OPT_RC=$?
  assert_eq "flash-modem trailing $_opt exits with code 2" "2" "$OPT_RC"
  assert_str_contains "flash-modem trailing $_opt prints requires a value error" "$OPT_OUT" "Option $_opt requires a value"
done

DEVICE_STAGE_DIR="$_fm_saved_stage_dir"
DEVICE_MANIFEST_FILE="$_fm_saved_manifest"
DEVICE_HOOK_PATH="$_fm_saved_hook"
DEVICE_EXPECTED_UID="$_fm_saved_uid"
ADB_BIN="$_fm_saved_adb"

# ============================================================================
# 10. vfat / msdos best-effort chmod/chown vs strict POSIX filesystem behavior
# ============================================================================
cat > "$MOCK_BIN/chown_fail" <<'EOF'
#!/bin/sh
exit 1
EOF
chmod 755 "$MOCK_BIN/chown_fail"

cat > "$MOCK_BIN/chmod_fail" <<'EOF'
#!/bin/sh
exit 1
EOF
chmod 755 "$MOCK_BIN/chmod_fail"

# pil_mount_fstype returns last matching entry for overmounts and fails on missing file
setup_case_env "fstype_lookup"
cat > "$PIL_PROC_MOUNTS" <<EOF
/dev/block/bootdevice/by-name/modem $PIL_FIRMWARE_MOUNT ext4 ro 0 0
/dev/block/bootdevice/by-name/modem $PIL_FIRMWARE_MOUNT vfat ro,uid=1000,gid=1000 0 0
EOF
assert_eq "pil_mount_fstype uses last matching overmount entry" "vfat" "$(pil_mount_fstype "$PIL_FIRMWARE_MOUNT")"
PIL_PROC_MOUNTS="$TMPDIR_ROOT/nonexistent_proc_mounts"
assert_fail "pil_mount_fstype fails when PIL_PROC_MOUNTS is missing" pil_mount_fstype "$PIL_FIRMWARE_MOUNT"

# vfat restore succeeds with OK_RESTORED even when chmod and chown exit 1
setup_case_env "vfat_restore"
cat > "$PIL_PROC_MOUNTS" <<EOF
/dev/block/bootdevice/by-name/modem $PIL_FIRMWARE_MOUNT vfat ro,uid=1000,gid=1000,fmask=0337 0 0
EOF
PIL_CHOWN_BIN="$MOCK_BIN/chown_fail"
PIL_CHMOD_BIN="$MOCK_BIN/chmod_fail"
assert_pass "vfat restore succeeds when chmod and chown exit 1" pil_guard_run
assert_eq "vfat restore status is OK_RESTORED" "OK_RESTORED" "$PIL_LAST_STATUS"
assert_eq "vfat restore performs exactly 2 mount calls (rw then ro)" "2" "$(wc -l < "$MOUNT_LOG" | tr -d ' ')"
assert_pass "vfat restored /firmware/image passes pil_check_dir" pil_check_dir "$PIL_FIRMWARE_IMAGE_DIR" "$PIL_MANIFEST_FILE"
assert_file_contains "vfat restore logs warning for chmod failure" "$PIL_BOOT_LOG" "WARN_PERM_IGNORED: chmod 0644 failed on vfat"
assert_file_contains "vfat restore logs warning for chown failure" "$PIL_BOOT_LOG" "WARN_PERM_IGNORED: chown 0:0 failed on vfat"
assert_file_contains "vfat restore logs chmod warning to kmsg" "$PIL_KMSG_PATH" "WARN_PERM_IGNORED: chmod 0644 failed on vfat"
assert_file_contains "vfat restore logs chown warning to kmsg" "$PIL_KMSG_PATH" "WARN_PERM_IGNORED: chown 0:0 failed on vfat"
assert_eq "vfat restore leaves zero temp or backup files" "0" \
  "$(find "$PIL_FIRMWARE_IMAGE_DIR" -maxdepth 1 \( -name '*.tmp.*' -o -name '*.bak.*' \) | wc -l | tr -d ' ')"

# POSIX filesystem (ext4) still aborts with FAIL_RESTORE on chown failure
setup_case_env "posix_chown_fail"
cat > "$PIL_PROC_MOUNTS" <<EOF
/dev/block/bootdevice/by-name/modem $PIL_FIRMWARE_MOUNT ext4 ro,seclabel 0 0
EOF
PIL_CHOWN_BIN="$MOCK_BIN/chown_fail"
assert_fail "ext4 restore aborts when chown fails" pil_guard_run
assert_eq "ext4 chown failure status is FAIL_RESTORE" "FAIL_RESTORE" "$PIL_LAST_STATUS"
assert_str_contains "ext4 chown failure error mentions chown" "$PIL_ERR" "failed to chown"

# POSIX filesystem (ext4) still aborts with FAIL_RESTORE on chmod failure
setup_case_env "posix_chmod_fail"
cat > "$PIL_PROC_MOUNTS" <<EOF
/dev/block/bootdevice/by-name/modem $PIL_FIRMWARE_MOUNT ext4 ro,seclabel 0 0
EOF
PIL_CHMOD_BIN="$MOCK_BIN/chmod_fail"
assert_fail "ext4 restore aborts when chmod fails" pil_guard_run
assert_eq "ext4 chmod failure status is FAIL_RESTORE" "FAIL_RESTORE" "$PIL_LAST_STATUS"
assert_str_contains "ext4 chmod failure error mentions chmod" "$PIL_ERR" "failed to chmod"

# ============================================================================
# 11. sha256sum -b binary-mode manifest entries do not trigger pathname globbing
# ============================================================================
setup_case_env "glob_manifest"
GLOB_WORKDIR="$TMPDIR_ROOT/glob_workdir"
mkdir -p "$GLOB_WORKDIR"
printf 'current\n' > "$GLOB_WORKDIR/a506_zap.mdt"
printf 'backup\n' > "$GLOB_WORKDIR/old_a506_zap.mdt"

BIN_MANIFEST="$TMPDIR_ROOT/a506_zap_binary.sha256"
EXPECTED_MDT_HASH=$(pil_sha256_file "$PIL_STAGE_DIR/a506_zap.mdt")
: > "$BIN_MANIFEST"
for _gm_seg in $PIL_SEGMENTS; do
  _gm_h=$(pil_sha256_file "$PIL_STAGE_DIR/$_gm_seg")
  printf '%s *%s\n' "$_gm_h" "$_gm_seg" >> "$BIN_MANIFEST"
done

PIL_GLOB_HASH=$(cd "$GLOB_WORKDIR" && pil_manifest_hash_for "$BIN_MANIFEST" "a506_zap.mdt")
PIL_GLOB_RC=$?
assert_eq "pil_manifest_hash_for parses *a506_zap.mdt without globbing (rc)" "0" "$PIL_GLOB_RC"
assert_eq "pil_manifest_hash_for returns expected hash for *a506_zap.mdt" "$EXPECTED_MDT_HASH" "$PIL_GLOB_HASH"

FLASH_GLOB_HASH=$(cd "$GLOB_WORKDIR" && flash_manifest_hash_for "$BIN_MANIFEST" "a506_zap.mdt")
FLASH_GLOB_RC=$?
assert_eq "flash_manifest_hash_for parses *a506_zap.mdt without globbing (rc)" "0" "$FLASH_GLOB_RC"
assert_eq "flash_manifest_hash_for returns expected hash for *a506_zap.mdt" "$EXPECTED_MDT_HASH" "$FLASH_GLOB_HASH"

BAD_EXTRA_MANIFEST="$TMPDIR_ROOT/a506_zap_bad_extra.sha256"
printf '%s *a506_zap.mdt extra_field\n' "$EXPECTED_MDT_HASH" > "$BAD_EXTRA_MANIFEST"
assert_fail "pil_manifest_hash_for still rejects extra third field" pil_manifest_hash_for "$BAD_EXTRA_MANIFEST" "a506_zap.mdt"
assert_fail "flash_manifest_hash_for still rejects extra third field" flash_manifest_hash_for "$BAD_EXTRA_MANIFEST" "a506_zap.mdt"

# ============================================================================
# 12. Mid-restore rollback prevents torn firmware (existing and missing segments)
# ============================================================================
# Mock mv that fails when committing staged .tmp -> a506_zap.b01, but allows rollback moves.
REAL_MV=$(command -v mv)
cat > "$MOCK_BIN/mv_fail_b01" <<EOF
#!/bin/sh
case "\$*" in
  *".a506_zap.b01.tmp."* )
    exit 1
    ;;
esac
exec "$REAL_MV" "\$@"
EOF
chmod 755 "$MOCK_BIN/mv_fail_b01"

# 12a. All 4 segments exist with old mismatched content -> rollback restores all 4 originals
setup_case_env "rollback_existing"
printf 'OLD-MDT-CONTENT\n' > "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.mdt"
printf 'OLD-B00-CONTENT\n' > "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.b00"
printf 'OLD-B01-CONTENT\n' > "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.b01"
printf 'OLD-B02-CONTENT\n' > "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.b02"
PIL_MV_BIN="$MOCK_BIN/mv_fail_b01"

assert_fail "mid-commit mv failure on b01 aborts restore" pil_guard_run
assert_eq "mid-commit failure status is FAIL_RESTORE" "FAIL_RESTORE" "$PIL_LAST_STATUS"
assert_file_contains "rollback restores original a506_zap.mdt" "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.mdt" "OLD-MDT-CONTENT"
assert_file_contains "rollback restores original a506_zap.b00" "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.b00" "OLD-B00-CONTENT"
assert_file_contains "rollback preserves original a506_zap.b01" "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.b01" "OLD-B01-CONTENT"
assert_file_contains "rollback preserves original a506_zap.b02" "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.b02" "OLD-B02-CONTENT"
assert_eq "rollback remounts rw then ro" "2" "$(wc -l < "$MOUNT_LOG" | tr -d ' ')"
assert_file_contains "rollback remounts ro after failure" "$MOUNT_LOG" "-o remount,ro $PIL_FIRMWARE_MOUNT"
assert_eq "rollback leaves zero temp or backup files" "0" \
  "$(find "$PIL_FIRMWARE_IMAGE_DIR" -maxdepth 1 \( -name '*.tmp.*' -o -name '*.bak.*' \) | wc -l | tr -d ' ')"

# 12b. Original b00 was missing before restore -> rollback restores mdt and removes newly moved b00
setup_case_env "rollback_missing_orig"
printf 'OLD-MDT-ONLY\n' > "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.mdt"
PIL_MV_BIN="$MOCK_BIN/mv_fail_b01"

assert_fail "mid-commit failure with missing original b00 aborts restore" pil_guard_run
assert_file_contains "rollback restores original a506_zap.mdt when b00 was missing" "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.mdt" "OLD-MDT-ONLY"
assert_fail "rollback removes newly moved a506_zap.b00 that had no backup" test -e "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.b00"
assert_fail "a506_zap.b01 remains absent after rollback" test -e "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.b01"
assert_fail "a506_zap.b02 remains absent after rollback" test -e "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.b02"
assert_eq "rollback with missing originals leaves zero temp or backup files" "0" \
  "$(find "$PIL_FIRMWARE_IMAGE_DIR" -maxdepth 1 \( -name '*.tmp.*' -o -name '*.bak.*' \) | wc -l | tr -d ' ')"

# 12c. Mid-staging failure on a later segment (b01) cleans up earlier .tmp files and skips commit
setup_case_env "mid_staging_cleanup"
cat > "$PIL_PROC_MOUNTS" <<EOF
/dev/block/bootdevice/by-name/modem $PIL_FIRMWARE_MOUNT ext4 ro,seclabel 0 0
EOF
printf 'ORIGINAL-LIVE-MDT\n' > "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.mdt"
printf 'ORIGINAL-LIVE-B00\n' > "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.b00"
printf 'ORIGINAL-LIVE-B01\n' > "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.b01"
printf 'ORIGINAL-LIVE-B02\n' > "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.b02"

STAGED_CHMOD_LOG="$TMPDIR_ROOT/staged_chmod.log"
MID_STAGE_MV_LOG="$TMPDIR_ROOT/mid_stage_mv.log"
: > "$STAGED_CHMOD_LOG"
: > "$MID_STAGE_MV_LOG"

REAL_CHMOD=$(command -v chmod)
cat > "$MOCK_BIN/chmod_fail_b01" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STAGED_CHMOD_LOG"
case "\$*" in
  *".a506_zap.b01.tmp."* )
    exit 1
    ;;
esac
exec "$REAL_CHMOD" "\$@"
EOF
chmod 755 "$MOCK_BIN/chmod_fail_b01"

cat > "$MOCK_BIN/mv_log_only" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$MID_STAGE_MV_LOG"
exec "$REAL_MV" "\$@"
EOF
chmod 755 "$MOCK_BIN/mv_log_only"

PIL_CHMOD_BIN="$MOCK_BIN/chmod_fail_b01"
PIL_MV_BIN="$MOCK_BIN/mv_log_only"

assert_fail "mid-staging failure on b01 aborts restore" pil_guard_run
assert_eq "mid-staging failure status is FAIL_RESTORE" "FAIL_RESTORE" "$PIL_LAST_STATUS"
assert_eq "mid-staging staged mdt and b00 before failing on b01" "3" "$(wc -l < "$STAGED_CHMOD_LOG" | tr -d ' ')"
assert_eq "mid-staging failure skips commit phase (zero mv calls)" "0" "$(wc -l < "$MID_STAGE_MV_LOG" | tr -d ' ')"
assert_file_contains "mid-staging failure keeps original a506_zap.mdt intact" "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.mdt" "ORIGINAL-LIVE-MDT"
assert_file_contains "mid-staging failure keeps original a506_zap.b00 intact" "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.b00" "ORIGINAL-LIVE-B00"
assert_file_contains "mid-staging failure keeps original a506_zap.b01 intact" "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.b01" "ORIGINAL-LIVE-B01"
assert_file_contains "mid-staging failure keeps original a506_zap.b02 intact" "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.b02" "ORIGINAL-LIVE-B02"
assert_eq "mid-staging failure cleans up earlier temp files" "0" \
  "$(find "$PIL_FIRMWARE_IMAGE_DIR" -maxdepth 1 \( -name '*.tmp.*' -o -name '*.bak.*' \) | wc -l | tr -d ' ')"
assert_eq "mid-staging failure performs 2 mount calls (rw then ro)" "2" "$(wc -l < "$MOUNT_LOG" | tr -d ' ')"
assert_eq "mid-staging failure op 1 is remount,rw" "mount -o remount,rw $PIL_FIRMWARE_MOUNT" "$(sed -n '1p' "$OP_LOG")"
assert_eq "mid-staging failure op 2 is sync" "sync" "$(sed -n '2p' "$OP_LOG")"
assert_eq "mid-staging failure op 3 is remount,ro" "mount -o remount,ro $PIL_FIRMWARE_MOUNT" "$(sed -n '3p' "$OP_LOG")"

# ============================================================================
# 13. Live fastboot flash in boot/flash-modem.sh succeeds without adb
# ============================================================================
FASTBOOT_LOG="$TMPDIR_ROOT/fastboot.log"
ADB_CALL_LOG="$TMPDIR_ROOT/adb_calls.log"
: > "$FASTBOOT_LOG"
: > "$ADB_CALL_LOG"

cat > "$MOCK_BIN/fastboot" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$FASTBOOT_LOG"
exit 0
EOF
chmod 755 "$MOCK_BIN/fastboot"

cat > "$MOCK_BIN/adb_unavailable" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$ADB_CALL_LOG"
echo "error: no devices/emulators found" >&2
exit 1
EOF
chmod 755 "$MOCK_BIN/adb_unavailable"

FASTBOOT_BIN="$MOCK_BIN/fastboot"
ADB_BIN="$MOCK_BIN/adb_unavailable"

LIVE_OUT=$(flash_modem_main --manifest "$PIL_MANIFEST_FILE" --serial "TBX704V" "$FAKE_MODEM_IMG" 2>&1)
LIVE_RC=$?
assert_eq "live fastboot flash succeeds without adb" "0" "$LIVE_RC"
assert_file_contains "live flash invokes fastboot flash modem with serial" "$FASTBOOT_LOG" "-s TBX704V flash modem $FAKE_MODEM_IMG"
assert_eq "live flash does not invoke adb while in fastboot mode" "0" "$(wc -l < "$ADB_CALL_LOG" | tr -d ' ')"
assert_str_contains "live flash instructs operator to run --verify-only" "$LIVE_OUT" "--verify-only"
assert_str_contains "live flash prints serial in --verify-only hint" "$LIVE_OUT" "--serial TBX704V"

# ============================================================================
# 14. Mode-matrix regression tests for boot/10-a506-zap-pil.sh (mksh-safe)
# ============================================================================
PIL_MODE_MOCK_BIN="$TMPDIR_ROOT/pil_mode_mock_bin"
mkdir -p "$PIL_MODE_MOCK_BIN"
cat > "$PIL_MODE_MOCK_BIN/stat" <<'EOF'
#!/bin/sh
if [ "$1" = "-c" ] && [ "$2" = "%u" ]; then
  printf '%s\n' "${MOCK_STAT_UID:-0}"
  exit 0
fi
if [ "$1" = "-c" ] && [ "$2" = "%a" ]; then
  if [ "${3:-}" = "${MOCK_STAT_TARGET:-}" ]; then
    printf '%s\n' "${MOCK_STAT_MODE:-}"
  else
    printf '%s\n' "${MOCK_STAT_DEFAULT_MODE:-0700}"
  fi
  exit 0
fi
exit 1
EOF
chmod 755 "$PIL_MODE_MOCK_BIN/stat"

PIL_MODE_DIR="$TMPDIR_ROOT/pil_mode_matrix"
mkdir -p "$PIL_MODE_DIR"
chmod 700 "$PIL_MODE_DIR"
PIL_MODE_FILE="$PIL_MODE_DIR/a506_zap.sha256"
printf 'manifest\n' > "$PIL_MODE_FILE"
chmod 600 "$PIL_MODE_FILE"

_pil_saved_path="$PATH"
PATH="$PIL_MODE_MOCK_BIN:$_pil_saved_path"
MOCK_STAT_UID="0"
MOCK_STAT_DEFAULT_MODE="0700"
export MOCK_STAT_UID MOCK_STAT_DEFAULT_MODE

for _m in 0755 0750 0700 0644 0640 0600 2755; do
  MOCK_STAT_MODE="$_m"
  export MOCK_STAT_MODE

  MOCK_STAT_TARGET="$PIL_MODE_DIR"
  export MOCK_STAT_TARGET
  assert_pass "10-a506-zap-pil.sh pil_verify_trusted_dir accepts safe mode $_m" \
    pil_verify_trusted_dir "$PIL_MODE_DIR" 0

  MOCK_STAT_TARGET="$PIL_MODE_FILE"
  export MOCK_STAT_TARGET
  assert_pass "10-a506-zap-pil.sh pil_verify_trusted_file accepts safe mode $_m" \
    pil_verify_trusted_file "$PIL_MODE_FILE" 0
done

for _m in 0777 0776 0775 0770 0720 0664 0602 0020 0002; do
  MOCK_STAT_MODE="$_m"
  export MOCK_STAT_MODE

  MOCK_STAT_TARGET="$PIL_MODE_DIR"
  export MOCK_STAT_TARGET
  assert_fail "10-a506-zap-pil.sh pil_verify_trusted_dir rejects unsafe mode $_m" \
    pil_verify_trusted_dir "$PIL_MODE_DIR" 0
  assert_str_contains "pil_verify_trusted_dir unsafe mode $_m error format" "$PIL_ERR" "unsafe mode $_m (group/world-writable)"

  MOCK_STAT_TARGET="$PIL_MODE_FILE"
  export MOCK_STAT_TARGET
  assert_fail "10-a506-zap-pil.sh pil_verify_trusted_file rejects unsafe mode $_m" \
    pil_verify_trusted_file "$PIL_MODE_FILE" 0
  assert_str_contains "pil_verify_trusted_file unsafe mode $_m error format" "$PIL_ERR" "unsafe mode $_m (group/world-writable)"
done

for _bad in "" "0888" "rwxr-xr-x"; do
  MOCK_STAT_MODE="$_bad"
  export MOCK_STAT_MODE
  MOCK_STAT_TARGET="$PIL_MODE_DIR"
  export MOCK_STAT_TARGET
  assert_fail "10-a506-zap-pil.sh pil_verify_trusted_dir fails closed on invalid stat mode '$_bad'" \
    pil_verify_trusted_dir "$PIL_MODE_DIR" 0
done

unset MOCK_STAT_UID MOCK_STAT_DEFAULT_MODE MOCK_STAT_MODE MOCK_STAT_TARGET
PATH="$_pil_saved_path"

# ============================================================================
# 15. Hardened rotation lock tests for boot/10-a506-zap-pil.sh
# ============================================================================
# 15a. 3-field owner record format (<pid> <mono> <token>) and 0600 permissions
setup_case_env "pil_lock_owner_format"
printf 'OWNER-FORMAT-LOG-CONTENT-EXCEEDING-32-BYTES-THRESHOLD\n' > "$PIL_BOOT_LOG"
chmod 600 "$PIL_BOOT_LOG"
PIL_OWNER_CAPTURE="$TMPDIR_ROOT/pil_owner_capture.txt"
PIL_OWNER_MODE_CAPTURE="$TMPDIR_ROOT/pil_owner_mode.txt"
PIL_LOCK_MODE_CAPTURE="$TMPDIR_ROOT/pil_lock_mode.txt"
REAL_CP_BIN=$(command -v cp)
MOCK_CP_INSPECT_BIN="$TMPDIR_ROOT/mock_cp_inspect_pil"
mkdir -p "$MOCK_CP_INSPECT_BIN"
cat > "$MOCK_CP_INSPECT_BIN/cp" <<EOF
#!/bin/sh
_owner="${PIL_BOOT_LOG}.rotate.lock/owner"
if [ -f "\$_owner" ]; then
  cat "\$_owner" > "$PIL_OWNER_CAPTURE"
  stat -c '%a' "\$_owner" 2>/dev/null || stat -f '%Lp' "\$_owner" 2>/dev/null
fi > "$PIL_OWNER_MODE_CAPTURE"
if [ -d "${PIL_BOOT_LOG}.rotate.lock" ]; then
  stat -c '%a' "${PIL_BOOT_LOG}.rotate.lock" 2>/dev/null || stat -f '%Lp' "${PIL_BOOT_LOG}.rotate.lock" 2>/dev/null
fi > "$PIL_LOCK_MODE_CAPTURE"
exec "$REAL_CP_BIN" "\$@"
EOF
chmod 755 "$MOCK_CP_INSPECT_BIN/cp"
_saved_path_pil_lock="$PATH"
PATH="$MOCK_CP_INSPECT_BIN:$_saved_path_pil_lock"
assert_pass "pil_rotate_log rotates cleanly while capturing 4-field owner record" \
  pil_rotate_log "$PIL_BOOT_LOG" 32 2 30 1
PATH="$_saved_path_pil_lock"
read -r _cap_pid _cap_mono _cap_tok _cap_boot _cap_extra < "$PIL_OWNER_CAPTURE"
assert_eq "pil_rotate_log owner record field 1 is current PID" "$$" "$_cap_pid"
assert_pass "pil_rotate_log owner record field 2 is numeric monotonic sec" sh -c 'case "$1" in 0|[1-9]*[!0-9]*) [ "$1" = "0" ] ;; [1-9]*) exit 0 ;; *) exit 1 ;; esac' _ "$_cap_mono"
assert_pass "pil_rotate_log owner record field 3 is non-empty token" test -n "$_cap_tok"
assert_pass "pil_rotate_log owner record field 4 is non-empty boot_id" test -n "$_cap_boot"
assert_eq "pil_rotate_log owner record has exactly 4 fields" "" "$_cap_extra"
assert_eq "pil_rotate_log owner file has mode 600" "600" "$(cat "$PIL_OWNER_MODE_CAPTURE")"
assert_eq "pil_rotate_log lock dir has mode 700" "700" "$(cat "$PIL_LOCK_MODE_CAPTURE")"
assert_eq "pil_rotate_log removes lock dir after rotation" "0" "$([ -e "${PIL_BOOT_LOG}.rotate.lock" ] && echo 1 || echo 0)"

# 15b. Dead PID with future wall-clock/monotonic timestamp reclaims immediately (< 2s)
setup_case_env "pil_lock_dead_future"
printf 'DEAD-PID-FUTURE-TS-CONTENT-EXCEEDING-32-BYTES-THRESHOLD\n' > "$PIL_BOOT_LOG"
chmod 600 "$PIL_BOOT_LOG"
mkdir -p "${PIL_BOOT_LOG}.rotate.lock"
chmod 700 "${PIL_BOOT_LOG}.rotate.lock"
printf '999999 999999999 dead_future_tok\n' > "${PIL_BOOT_LOG}.rotate.lock/owner"
_pil_t0=$(_pil_rotate_now_mono || echo 0)
assert_pass "pil_rotate_log reclaims dead-PID lock with future timestamp" \
  pil_rotate_log "$PIL_BOOT_LOG" 32 2 30 5
_pil_t1=$(_pil_rotate_now_mono || echo 0)
assert_file_contains "dead-PID future-ts lock rotates content to .1" "${PIL_BOOT_LOG}.1" "DEAD-PID-FUTURE-TS-CONTENT"
assert_eq "dead-PID future-ts lock truncates active log" "0" "$(pil_get_size "$PIL_BOOT_LOG")"
assert_eq "dead-PID future-ts lock cleans up lock dir" "0" "$([ -e "${PIL_BOOT_LOG}.rotate.lock" ] && echo 1 || echo 0)"
assert_pass "dead-PID future-ts lock reclaimed without stalling" test $((_pil_t1 - _pil_t0)) -le 2

# 15c. Forward wall-clock step does not steal live 3-field lock with stale mtime
setup_case_env "pil_lock_fwd_clock"
printf 'FWD-CLOCK-LIVE-LOCK-CONTENT-EXCEEDING-32-BYTES-THRESHOLD\n' > "$PIL_BOOT_LOG"
chmod 600 "$PIL_BOOT_LOG"
mkdir -p "${PIL_BOOT_LOG}.rotate.lock"
chmod 700 "${PIL_BOOT_LOG}.rotate.lock"
_pil_mono_now=$(_pil_rotate_now_mono || echo 100)
printf '%s %s pil_live_tok\n' "$$" "$_pil_mono_now" > "${PIL_BOOT_LOG}.rotate.lock/owner"
touch -t 202001010000 "${PIL_BOOT_LOG}.rotate.lock" 2>/dev/null || true
MOCK_FUTURE_DATE_BIN="$TMPDIR_ROOT/mock_future_date_pil"
mkdir -p "$MOCK_FUTURE_DATE_BIN"
cat > "$MOCK_FUTURE_DATE_BIN/date" <<'EOF'
#!/bin/sh
printf '2000000000\n'
EOF
chmod 755 "$MOCK_FUTURE_DATE_BIN/date"
PATH="$MOCK_FUTURE_DATE_BIN:$_saved_path_pil_lock"
assert_pass "pil_rotate_log exits 0 during forward wall-clock step under live lock" \
  pil_rotate_log "$PIL_BOOT_LOG" 32 2 30 0
PATH="$_saved_path_pil_lock"
assert_pass "forward wall-clock step preserves live lock dir" test -d "${PIL_BOOT_LOG}.rotate.lock"
assert_file_contains "forward wall-clock step preserves live owner token" "${PIL_BOOT_LOG}.rotate.lock/owner" "pil_live_tok"
assert_file_contains "forward wall-clock step preserves active log" "$PIL_BOOT_LOG" "FWD-CLOCK-LIVE-LOCK-CONTENT"
rm -rf "${PIL_BOOT_LOG}.rotate.lock"

# 15d. Zombie PID owner is detected via LOG_ROTATE_PROC_ROOT and reclaimed immediately
setup_case_env "pil_lock_zombie"
printf 'ZOMBIE-PID-LOCK-CONTENT-EXCEEDING-32-BYTES-THRESHOLD\n' > "$PIL_BOOT_LOG"
chmod 600 "$PIL_BOOT_LOG"
PIL_FAKE_PROC="$TMPDIR_ROOT/pil_fake_proc"
mkdir -p "$PIL_FAKE_PROC/$$"
printf '%s (sh) Z 1 1 1 0 -1 0 0 0 0 0\n' "$$" > "$PIL_FAKE_PROC/$$/stat"
mkdir -p "${PIL_BOOT_LOG}.rotate.lock"
printf '%s 999999999 pil_zombie_tok\n' "$$" > "${PIL_BOOT_LOG}.rotate.lock/owner"
assert_pass "pil_rotate_log reclaims zombie PID lock immediately" \
  env LOG_ROTATE_PROC_ROOT="$PIL_FAKE_PROC" sh -c 'LIB_ONLY=1; . "$1"; pil_rotate_log "$2" 32 2 30 5' _ "$REPO_ROOT/boot/10-a506-zap-pil.sh" "$PIL_BOOT_LOG"
assert_file_contains "zombie PID lock rotates content to .1" "${PIL_BOOT_LOG}.1" "ZOMBIE-PID-LOCK-CONTENT"
assert_eq "zombie PID lock truncates active log" "0" "$(pil_get_size "$PIL_BOOT_LOG")"
assert_eq "zombie PID lock cleans up lock dir" "0" "$([ -e "${PIL_BOOT_LOG}.rotate.lock" ] && echo 1 || echo 0)"

# 15e. Unreadable /proc/uptime under live lock exits bounded without deleting lock
setup_case_env "pil_lock_no_uptime"
printf 'NO-UPTIME-LIVE-LOCK-CONTENT-EXCEEDING-32-BYTES-THRESHOLD\n' > "$PIL_BOOT_LOG"
chmod 600 "$PIL_BOOT_LOG"
mkdir -p "${PIL_BOOT_LOG}.rotate.lock"
printf '%s 100 pil_noup_tok\n' "$$" > "${PIL_BOOT_LOG}.rotate.lock/owner"
assert_pass "pil_rotate_log handles unreadable /proc/uptime bounded under live lock" \
  env LOG_ROTATE_PROC_UPTIME="/nonexistent/proc/uptime" sh -c 'LIB_ONLY=1; . "$1"; pil_rotate_log "$2" 32 2 1 1' _ "$REPO_ROOT/boot/10-a506-zap-pil.sh" "$PIL_BOOT_LOG"
assert_pass "unreadable /proc/uptime preserves live lock dir" test -d "${PIL_BOOT_LOG}.rotate.lock"
assert_file_contains "unreadable /proc/uptime preserves live owner file" "${PIL_BOOT_LOG}.rotate.lock/owner" "pil_noup_tok"
rm -rf "${PIL_BOOT_LOG}.rotate.lock"

# 15f. _pil_release_rotate_lock refuses mismatched token and symlinked owner file
setup_case_env "pil_lock_release_guard"
PIL_OWN_LOCK="${PIL_BOOT_LOG}.rotate.lock"
mkdir -p "$PIL_OWN_LOCK"
printf '%s 100 foreign_pil_tok\n' "$$" > "$PIL_OWN_LOCK/owner"
_pil_release_rotate_lock "$PIL_OWN_LOCK" "$$" "my_old_pil_tok"
assert_pass "_pil_release_rotate_lock leaves foreign lock dir intact" test -d "$PIL_OWN_LOCK"
assert_file_contains "_pil_release_rotate_lock preserves foreign owner token" "$PIL_OWN_LOCK/owner" "foreign_pil_tok"
rm -f "$PIL_OWN_LOCK/owner"
PIL_DECOY_OWNER="$TMPDIR_ROOT/pil_decoy_owner"
printf '%s 100 my_old_pil_tok\n' "$$" > "$PIL_DECOY_OWNER"
ln -s "$PIL_DECOY_OWNER" "$PIL_OWN_LOCK/owner"
_pil_release_rotate_lock "$PIL_OWN_LOCK" "$$" "my_old_pil_tok"
assert_pass "_pil_release_rotate_lock refuses symlinked owner file (lock dir intact)" test -d "$PIL_OWN_LOCK"
assert_pass "_pil_release_rotate_lock refuses symlinked owner file (decoy intact)" test -f "$PIL_DECOY_OWNER"
rm -rf "$PIL_OWN_LOCK" "$PIL_DECOY_OWNER"

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
