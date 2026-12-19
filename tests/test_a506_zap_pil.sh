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
MOCK_MOUNT_FAIL_MODE=""

write_mock_mount() {
  _mm_fail="${1:-}"
  cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$MOUNT_LOG"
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
  PIL_KMSG_PATH="$_sc_root/kmsg"
  PIL_EXPECTED_UID="$CURRENT_UID"
  PIL_TARGET_OWNER="0:0"
  PIL_MOUNT_BIN="$MOCK_BIN/mount"
  PIL_CHMOD_BIN="chmod"
  PIL_CHOWN_BIN="$MOCK_BIN/chown"
  PIL_MV_BIN="mv"
  PIL_RESTORECON_BIN="$MOCK_BIN/restorecon"

  : > "$PIL_KMSG_PATH"
  : > "$MOUNT_LOG"
  : > "$RESTORECON_LOG"
  : > "$CHOWN_LOG"
  write_mock_mount ""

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
KMSG_PATH="$DECK_TEST_ROOT/kmsg"
PIL_STATUS_FILE="$DECK_TEST_ROOT/stage/pil_status"
PIL_FIRMWARE_IMAGE_DIR="$DECK_TEST_ROOT/fw_img"
DECK_EXPECTED_UID="$CURRENT_UID"
: > "$KMSG_PATH"

printf 'status=OK_RESTORED detail=/firmware/image\n' > "$PIL_STATUS_FILE"
chmod 644 "$PIL_STATUS_FILE"
for _s in a506_zap.mdt a506_zap.b00 a506_zap.b01 a506_zap.b02; do
  printf 'ok\n' > "$PIL_FIRMWARE_IMAGE_DIR/$_s"
done

check_pil_guard_status "$CURRENT_UID"
assert_file_contains "99-deck.sh records PIL status to host deck.log" "$HOST_LOG" "[BOOT][PIL] a506_zap guard: status=OK_RESTORED"
assert_file_contains "99-deck.sh records firmware_image=PRESENT to host deck.log" "$HOST_LOG" "firmware_image=PRESENT"
assert_file_contains "99-deck.sh records PIL status to kmsg" "$KMSG_PATH" "[BOOT][PIL] a506_zap guard: status=OK_RESTORED"

rm -f "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.b02"
check_pil_guard_status "$CURRENT_UID"
assert_file_contains "99-deck.sh detects missing segment in firmware_image" "$HOST_LOG" "firmware_image=MISSING(a506_zap.b02)"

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
# 10. VFAT chmod/chown failures are non-fatal and still restore all segments
# ============================================================================
setup_case_env "vfat_chmod_chown_fail"
copy_valid_to_firmware_image
printf 'WRONG-MODEM-VARIANT-B00\n' > "$PIL_FIRMWARE_IMAGE_DIR/a506_zap.b00"

cat > "$MOCK_BIN/chmod_eperm" <<'EOF'
#!/bin/sh
exit 1
EOF
chmod 755 "$MOCK_BIN/chmod_eperm"

cat > "$MOCK_BIN/chown_eperm" <<'EOF'
#!/bin/sh
exit 1
EOF
chmod 755 "$MOCK_BIN/chown_eperm"

PIL_CHMOD_BIN="$MOCK_BIN/chmod_eperm"
PIL_CHOWN_BIN="$MOCK_BIN/chown_eperm"

assert_pass "VFAT failing chmod and chown still restore segments" pil_guard_run
assert_eq "VFAT restore status is OK_RESTORED" "OK_RESTORED" "$PIL_LAST_STATUS"
assert_eq "VFAT restore performs exactly 2 mount calls (rw then ro)" "2" "$(wc -l < "$MOUNT_LOG" | tr -d ' ')"
assert_pass "VFAT post-restore /firmware/image passes pil_check_dir" pil_check_dir "$PIL_FIRMWARE_IMAGE_DIR" "$PIL_MANIFEST_FILE"
assert_file_contains "VFAT restore logs chmod warning to boot log" "$PIL_BOOT_LOG" "WARN_CHMOD"
assert_file_contains "VFAT restore logs chown warning to boot log" "$PIL_BOOT_LOG" "WARN_CHOWN"
assert_file_contains "VFAT restore logs chmod warning to kmsg" "$PIL_KMSG_PATH" "WARN_CHMOD"
assert_file_contains "VFAT restore logs chown warning to kmsg" "$PIL_KMSG_PATH" "WARN_CHOWN"
assert_eq "VFAT restore leaves zero temp or backup files" "0" \
  "$(find "$PIL_FIRMWARE_IMAGE_DIR" -maxdepth 1 \( -name '*.tmp.*' -o -name '*.bak.*' \) | wc -l | tr -d ' ')"

# ============================================================================
# 11. Mid-restore rollback prevents torn firmware (existing and missing segments)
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

# 11a. All 4 segments exist with old mismatched content -> rollback restores all 4 originals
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

# 11b. Original b00 was missing before restore -> rollback restores mdt and removes newly moved b00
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
# 12. Live fastboot flash in boot/flash-modem.sh succeeds without adb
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

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
