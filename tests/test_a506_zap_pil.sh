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
  _mm_stderr="${2:-}"
  cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$MOUNT_LOG"
printf 'mount %s\n' "\$*" >> "$OP_LOG"
case "\$*" in
  *"remount,$_mm_fail"*)
    if [ -n "$_mm_fail" ]; then
      if [ -n "$_mm_stderr" ]; then
        printf '%s\n' "$_mm_stderr" >&2
      fi
      exit 1
    fi
    ;;
esac
_mm_mode=""
case "\$*" in
  *"remount,rw"*) _mm_mode="rw" ;;
  *"remount,ro"*) _mm_mode="ro" ;;
esac
if [ -n "\$_mm_mode" ] && [ -n "${PIL_PROC_MOUNTS:-}" ] && [ -f "$PIL_PROC_MOUNTS" ] && [ -s "$PIL_PROC_MOUNTS" ]; then
  _mm_tmp="${PIL_PROC_MOUNTS}.mock.$$"
  : > "\$_mm_tmp"
  while IFS=' ' read -r _mm_d _mm_mp _mm_t _mm_o _mm_rest || [ -n "\$_mm_d" ]; do
    if [ "\$_mm_mp" = "$PIL_FIRMWARE_MOUNT" ] && [ -n "\$_mm_o" ]; then
      case ",\$_mm_o," in
        *,ro,*)
          _mm_o=\$(printf '%s' "\$_mm_o" | sed "s/^ro,/\$_mm_mode,/; s/,ro,/,\$_mm_mode,/; s/,ro\$/,\$_mm_mode/; s/^ro\$/\$_mm_mode/")
          ;;
        *,rw,*)
          _mm_o=\$(printf '%s' "\$_mm_o" | sed "s/^rw,/\$_mm_mode,/; s/,rw,/,\$_mm_mode,/; s/,rw\$/,\$_mm_mode/; s/^rw\$/\$_mm_mode/")
          ;;
      esac
    fi
    printf '%s %s %s %s %s\n' "\$_mm_d" "\$_mm_mp" "\$_mm_t" "\$_mm_o" "\$_mm_rest" >> "\$_mm_tmp"
  done < "$PIL_PROC_MOUNTS"
  mv -f "\$_mm_tmp" "$PIL_PROC_MOUNTS"
fi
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
  PIL_REMOUNT_RO_RETRIES=5
  PIL_REMOUNT_RO_DELAY=0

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
pil_log "POST-SYMLINK-BACKUP-ENTRY"
assert_eq "symlinked backup .1 decoy target is untouched" "DECOY-BACKUP-ORIGINAL" "$(cat "$DECOY_BAK")"
assert_eq "symlinked backup .1 remains a symlink" "1" "$([ -L "${PIL_BOOT_LOG}.1" ] && echo 1 || echo 0)"
assert_file_contains "active pil_guard.log still receives new entry" "$PIL_BOOT_LOG" "POST-SYMLINK-BACKUP-ENTRY"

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
# 14. Signal trap (SIGTERM) during read-write window cleans up and remounts ro
# ============================================================================
# 14a. SIGTERM during Phase 1 (after .tmp.$$ creation)
setup_case_env "sigterm_phase1"
cat > "$PIL_PROC_MOUNTS" <<EOF
/dev/block/bootdevice/by-name/modem $PIL_FIRMWARE_MOUNT vfat ro,uid=1000,gid=1000 0 0
EOF
write_mock_mount ""
TMP_SEEN_FLAG="$TMPDIR_ROOT/sigterm_p1_tmp_seen"
rm -f "$TMP_SEEN_FLAG"
cat > "$MOCK_BIN/chown_sigterm" <<EOF
#!/bin/sh
_target="\$2"
if [ -f "\$_target" ]; then
  printf '%s\n' "\$_target" > "$TMP_SEEN_FLAG"
fi
kill -TERM "\$PPID"
exit 0
EOF
chmod 755 "$MOCK_BIN/chown_sigterm"

(
  PIL_CHOWN_BIN="$MOCK_BIN/chown_sigterm"
  pil_guard_run
)
SIGTERM_P1_RC=$?
assert_eq "SIGTERM during Phase 1 exits non-zero (143)" "143" "$SIGTERM_P1_RC"
assert_pass "Phase 1 temp file existed before SIGTERM" test -s "$TMP_SEEN_FLAG"
assert_eq "SIGTERM trap removes active .tmp files on /firmware/image" "0" \
  "$(find "$PIL_FIRMWARE_IMAGE_DIR" -maxdepth 1 -name '*.tmp.*' | wc -l | tr -d ' ')"
assert_file_contains "SIGTERM trap invokes mount -o remount,ro" "$MOUNT_LOG" "-o remount,ro $PIL_FIRMWARE_MOUNT"
assert_eq "SIGTERM trap returns /proc/mounts to ro" "ro,uid=1000,gid=1000" "$(pil_mount_opts "$PIL_FIRMWARE_MOUNT")"
assert_eq "SIGTERM trap runs sync before remount,ro" "1" "$(wc -l < "$SYNC_LOG" | tr -d ' ')"
assert_file_contains "SIGTERM trap records FAIL_RESTORE in pil_status" "$PIL_STATUS_FILE" "status=FAIL_RESTORE"
assert_file_contains "SIGTERM trap records SIGTERM in pil_status" "$PIL_STATUS_FILE" "SIGTERM"
assert_file_contains "SIGTERM trap logs interruption to kmsg" "$PIL_KMSG_PATH" "SIGTERM"
assert_file_contains "SIGTERM trap logs interruption to pil_guard.log" "$PIL_BOOT_LOG" "SIGTERM"

# 14b. SIGTERM during Phase 2b (after /data rollback dir is created)
setup_case_env "sigterm_phase2b"
printf 'OLD-MDT\n' > "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.mdt"
cat > "$PIL_PROC_MOUNTS" <<EOF
/dev/block/bootdevice/by-name/modem $PIL_FIRMWARE_MOUNT vfat ro,uid=1000,gid=1000 0 0
EOF
write_mock_mount ""
RB_SEEN_FILE="$TMPDIR_ROOT/sigterm_p2b_rb_seen"
rm -f "$RB_SEEN_FILE"
cat > "$MOCK_BIN/mv_sigterm" <<EOF
#!/bin/sh
find "$PIL_STAGE_DIR" -maxdepth 1 -type d -name '.rollback.*' > "$RB_SEEN_FILE"
kill -TERM "\$PPID"
exit 0
EOF
chmod 755 "$MOCK_BIN/mv_sigterm"

(
  PIL_MV_BIN="$MOCK_BIN/mv_sigterm"
  pil_guard_run
)
SIGTERM_P2B_RC=$?
assert_eq "SIGTERM during Phase 2b exits non-zero (143)" "143" "$SIGTERM_P2B_RC"
assert_pass "Phase 2b rollback dir existed under PIL_STAGE_DIR before SIGTERM" test -s "$RB_SEEN_FILE"
assert_eq "SIGTERM trap removes active .tmp files in Phase 2b" "0" \
  "$(find "$PIL_FIRMWARE_IMAGE_DIR" -maxdepth 1 -name '*.tmp.*' | wc -l | tr -d ' ')"
assert_eq "SIGTERM trap removes off-partition .rollback.* dir under PIL_STAGE_DIR" "0" \
  "$(find "$PIL_STAGE_DIR" -maxdepth 1 -name '.rollback.*' | wc -l | tr -d ' ')"
assert_file_contains "SIGTERM trap in Phase 2b invokes mount -o remount,ro" "$MOUNT_LOG" "-o remount,ro $PIL_FIRMWARE_MOUNT"
assert_eq "SIGTERM trap in Phase 2b returns /proc/mounts to ro" "ro,uid=1000,gid=1000" "$(pil_mount_opts "$PIL_FIRMWARE_MOUNT")"

# ============================================================================
# 15. remount,ro retries on transient EBUSY and captures mount stderr on failure
# ============================================================================
# 15a. Transient EBUSY on first remount,ro succeeds on second attempt -> OK_RESTORED
setup_case_env "transient_ebusy"
cat > "$PIL_PROC_MOUNTS" <<EOF
/dev/block/bootdevice/by-name/modem $PIL_FIRMWARE_MOUNT vfat ro,uid=1000,gid=1000 0 0
EOF
EBUSY_COUNT_FILE="$TMPDIR_ROOT/ebusy_count"
printf '0\n' > "$EBUSY_COUNT_FILE"
cat > "$MOCK_BIN/mount_transient_ebusy" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$MOUNT_LOG"
case "\$*" in
  *"remount,ro"*)
    _c=\$(cat "$EBUSY_COUNT_FILE")
    _c=\$((_c + 1))
    printf '%s\n' "\$_c" > "$EBUSY_COUNT_FILE"
    if [ "\$_c" -eq 1 ]; then
      echo "mount: $PIL_FIRMWARE_MOUNT: Device or resource busy" >&2
      exit 1
    fi
    sed 's/rw,/ro,/g' "$PIL_PROC_MOUNTS" > "${PIL_PROC_MOUNTS}.tmp" && mv -f "${PIL_PROC_MOUNTS}.tmp" "$PIL_PROC_MOUNTS"
    exit 0
    ;;
  *"remount,rw"*)
    sed 's/ro,/rw,/g' "$PIL_PROC_MOUNTS" > "${PIL_PROC_MOUNTS}.tmp" && mv -f "${PIL_PROC_MOUNTS}.tmp" "$PIL_PROC_MOUNTS"
    exit 0
    ;;
esac
exit 0
EOF
chmod 755 "$MOCK_BIN/mount_transient_ebusy"
PIL_MOUNT_BIN="$MOCK_BIN/mount_transient_ebusy"
PIL_REMOUNT_RO_RETRIES=4
PIL_REMOUNT_RO_DELAY=0

assert_pass "transient EBUSY on first remount,ro recovers on retry" pil_guard_run
assert_eq "transient EBUSY final status is OK_RESTORED" "OK_RESTORED" "$PIL_LAST_STATUS"
assert_eq "transient EBUSY performed 2 remount,ro attempts" "2" "$(cat "$EBUSY_COUNT_FILE")"
assert_eq "transient EBUSY performed 2 sync calls (initial + retry)" "2" "$(wc -l < "$SYNC_LOG" | tr -d ' ')"
assert_file_contains "transient EBUSY logs retry warning with stderr" "$PIL_BOOT_LOG" "Device or resource busy"

# 15b. Persistent EBUSY exhausts retries and records stderr in PIL_ERR, pil_guard.log, pil_status
setup_case_env "persistent_ebusy"
PIL_REMOUNT_RO_RETRIES=3
PIL_REMOUNT_RO_DELAY=0
write_mock_mount "ro" "mount: $PIL_FIRMWARE_MOUNT: Device or resource busy"

assert_fail "persistent EBUSY exhausts retries and fails restore" pil_guard_run
assert_eq "persistent EBUSY status is FAIL_RESTORE" "FAIL_RESTORE" "$PIL_LAST_STATUS"
assert_eq "persistent EBUSY performed 4 mount calls (1 rw + 3 ro)" "4" "$(wc -l < "$MOUNT_LOG" | tr -d ' ')"
assert_str_contains "persistent EBUSY PIL_ERR includes mount stderr" "$PIL_ERR" "Device or resource busy"
assert_str_contains "persistent EBUSY PIL_ERR includes attempt count" "$PIL_ERR" "3 attempts"
assert_file_contains "persistent EBUSY pil_status includes mount stderr" "$PIL_STATUS_FILE" "Device or resource busy"
assert_file_contains "persistent EBUSY pil_guard.log includes mount stderr" "$PIL_BOOT_LOG" "Device or resource busy"

# ============================================================================
# 16. /proc/mounts verification detects silent mount exit 0 without ro switch
# ============================================================================
setup_case_env "proc_mounts_noop"
cat > "$PIL_PROC_MOUNTS" <<EOF
/dev/block/bootdevice/by-name/modem $PIL_FIRMWARE_MOUNT vfat ro,uid=1000 0 0
/dev/block/bootdevice/by-name/modem $PIL_FIRMWARE_MOUNT vfat ro,uid=1000,gid=1000 0 0
EOF
cat > "$MOCK_BIN/mount_noop_ro" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$MOUNT_LOG"
case "\$*" in
  *"remount,rw"*)
    # Update only the last matching entry to rw (overmount simulation)
    cat > "$PIL_PROC_MOUNTS" <<MOUNTS_EOF
/dev/block/bootdevice/by-name/modem $PIL_FIRMWARE_MOUNT vfat ro,uid=1000 0 0
/dev/block/bootdevice/by-name/modem $PIL_FIRMWARE_MOUNT vfat rw,uid=1000,gid=1000 0 0
MOUNTS_EOF
    exit 0
    ;;
  *"remount,ro"*)
    # Exit 0 WITHOUT switching /proc/mounts back to ro
    exit 0
    ;;
esac
exit 0
EOF
chmod 755 "$MOCK_BIN/mount_noop_ro"
PIL_MOUNT_BIN="$MOCK_BIN/mount_noop_ro"
PIL_REMOUNT_RO_RETRIES=3
PIL_REMOUNT_RO_DELAY=0

assert_fail "silent mount exit 0 without ro switch in /proc/mounts fails restore" pil_guard_run
assert_eq "silent mount no-op status is FAIL_RESTORE" "FAIL_RESTORE" "$PIL_LAST_STATUS"
assert_eq "silent mount no-op retried remount,ro 3 times" "4" "$(wc -l < "$MOUNT_LOG" | tr -d ' ')"
assert_str_contains "silent mount no-op PIL_ERR mentions expected ro" "$PIL_ERR" "expected ro"
assert_file_contains "silent mount no-op pil_status mentions expected ro" "$PIL_STATUS_FILE" "expected ro"

# ============================================================================
# 17. Pre-existing orphan files and stale rollback dirs are swept; symlinks skipped
# ============================================================================
setup_case_env "orphan_sweep"
printf 'STALE-TMP\n' > "$PIL_FIRMWARE_IMAGE_DIR/.a506_zap.mdt.tmp.99999"
printf 'STALE-BAK\n' > "$PIL_FIRMWARE_IMAGE_DIR/.a506_zap.b00.bak.99999"

ORPHAN_DECOY_TMP="$TMPDIR_ROOT/orphan_decoy_tmp"
ORPHAN_DECOY_BAK="$TMPDIR_ROOT/orphan_decoy_bak"
printf 'DECOY-TMP-INTACT\n' > "$ORPHAN_DECOY_TMP"
printf 'DECOY-BAK-INTACT\n' > "$ORPHAN_DECOY_BAK"
ln -s "$ORPHAN_DECOY_TMP" "$PIL_FIRMWARE_IMAGE_DIR/.a506_zap.b01.tmp.88888"
ln -s "$ORPHAN_DECOY_BAK" "$PIL_FIRMWARE_IMAGE_DIR/.a506_zap.b02.bak.88888"

mkdir -p "$PIL_STAGE_DIR/.rollback.77777"
printf 'OLD-RB-DATA\n' > "$PIL_STAGE_DIR/.rollback.77777/a506_zap.mdt"
RB_DECOY_DIR="$TMPDIR_ROOT/rb_decoy_dir"
mkdir -p "$RB_DECOY_DIR"
printf 'RB-DECOY-INTACT\n' > "$RB_DECOY_DIR/keep"
ln -s "$RB_DECOY_DIR" "$PIL_STAGE_DIR/.rollback.66666"

assert_pass "restore succeeds while sweeping pre-existing orphans and stale rollbacks" pil_guard_run
assert_eq "orphan sweep status is OK_RESTORED" "OK_RESTORED" "$PIL_LAST_STATUS"
assert_fail "regular .tmp.99999 orphan is removed" test -e "$PIL_FIRMWARE_IMAGE_DIR/.a506_zap.mdt.tmp.99999"
assert_fail "regular .bak.99999 orphan is removed" test -e "$PIL_FIRMWARE_IMAGE_DIR/.a506_zap.b00.bak.99999"
assert_pass "symlinked .tmp.88888 orphan is skipped (not removed)" test -L "$PIL_FIRMWARE_IMAGE_DIR/.a506_zap.b01.tmp.88888"
assert_pass "symlinked .bak.88888 orphan is skipped (not removed)" test -L "$PIL_FIRMWARE_IMAGE_DIR/.a506_zap.b02.bak.88888"
assert_eq "symlinked .tmp decoy target is untouched" "DECOY-TMP-INTACT" "$(cat "$ORPHAN_DECOY_TMP")"
assert_eq "symlinked .bak decoy target is untouched" "DECOY-BAK-INTACT" "$(cat "$ORPHAN_DECOY_BAK")"
assert_file_contains "orphan removal logged to pil_guard.log" "$PIL_BOOT_LOG" "ORPHAN_REMOVED"
assert_file_contains "symlinked orphan skip logged to pil_guard.log" "$PIL_BOOT_LOG" "WARN_ORPHAN_SYMLINK"
assert_fail "stale .rollback.77777 directory is removed" test -e "$PIL_STAGE_DIR/.rollback.77777"
assert_pass "symlinked .rollback.66666 is skipped" test -L "$PIL_STAGE_DIR/.rollback.66666"
assert_eq "symlinked rollback decoy dir is untouched" "RB-DECOY-INTACT" "$(cat "$RB_DECOY_DIR/keep")"
assert_file_contains "stale rollback removal logged to pil_guard.log" "$PIL_BOOT_LOG" "ROLLBACK_CLEANED"

# ============================================================================
# 18. Phase 2a rollback backups live in private 0700 dir under PIL_STAGE_DIR (/data)
# ============================================================================
setup_case_env "off_partition_rollback_dir"
printf 'LIVE-MDT-V0\n' > "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.mdt"
printf 'LIVE-B00-V0\n' > "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.b00"

RB_CHECK_LOG="$TMPDIR_ROOT/rb_check.log"
: > "$RB_CHECK_LOG"
cat > "$MOCK_BIN/mv_inspect_rb" <<EOF
#!/bin/sh
if [ ! -s "$RB_CHECK_LOG" ]; then
  _fw_bak_cnt=\$(find "$PIL_FIRMWARE_IMAGE_DIR" -maxdepth 1 -name '*.bak.*' | wc -l | tr -d ' ')
  _rb_dir=\$(find "$PIL_STAGE_DIR" -maxdepth 1 -type d -name '.rollback.*' | head -n 1)
  _rb_mode=""
  _rb_has_mdt=0
  if [ -n "\$_rb_dir" ]; then
    _rb_mode=\$(stat -c '%a' "\$_rb_dir" 2>/dev/null || stat -f '%Lp' "\$_rb_dir" 2>/dev/null || true)
    [ -f "\$_rb_dir/a506_zap.mdt" ] && _rb_has_mdt=1
  fi
  printf 'fw_bak=%s rb_mode=%s rb_has_mdt=%s\n' "\$_fw_bak_cnt" "\$_rb_mode" "\$_rb_has_mdt" > "$RB_CHECK_LOG"
fi
exec "$REAL_MV" "\$@"
EOF
chmod 755 "$MOCK_BIN/mv_inspect_rb"
PIL_MV_BIN="$MOCK_BIN/mv_inspect_rb"

assert_pass "restore with off-partition rollback staging succeeds" pil_guard_run
assert_file_contains "zero .bak.* files exist on /firmware/image during Phase 2b" "$RB_CHECK_LOG" "fw_bak=0"
assert_file_contains "rollback dir under PIL_STAGE_DIR has private mode 700" "$RB_CHECK_LOG" "rb_mode=700"
assert_file_contains "rollback dir under PIL_STAGE_DIR contains backed-up live segment" "$RB_CHECK_LOG" "rb_has_mdt=1"
assert_eq "rollback dir under PIL_STAGE_DIR is cleaned up after restore" "0" \
  "$(find "$PIL_STAGE_DIR" -maxdepth 1 -name '.rollback.*' | wc -l | tr -d ' ')"

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
