#!/bin/sh
# scripts/deploy.sh - Manifest-driven POSIX ustar deploy script for ghost-deck.
#
# Packages only allowlisted runtime files from deploy-manifest.txt into a POSIX
# ustar archive (compatible with Android toybox tar), optionally bundles an
# offline Python wheelhouse, pushes via /data/local/tmp, preserves device-local
# state files, enforces uid 0 ownership and safe modes, and runs trust checks.
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)

MANIFEST="$REPO_ROOT/deploy-manifest.txt"
REQUIREMENTS="$REPO_ROOT/requirements.txt"
CHROOT="/data/local/linux"
BOOT_SERVICE_DIR="/data/adb/service.d"
STAGE2_SERVICE="/data/adb/modules/stage2/service.sh"
REMOTE_TMP_TAR="/data/local/tmp/ghost-deck-deploy.tar"

DRY_RUN=0
OUTPUT_ARCHIVE=""
WHEELHOUSE_DIR=""
ADB_SERIAL=""
LOCAL_APPLY_DIR=""

usage() {
  cat <<'EOF'
Usage: scripts/deploy.sh [options]

Options:
  --dry-run                  Build the ustar archive locally and exit without calling adb.
  -o, --output <path>        Destination path for the generated ustar archive.
  --wheelhouse <dir>         Bundle wheels/sdists from <dir> + requirements.txt and
                             install offline in the chroot via pip --no-index --find-links.
  --manifest <path>          Path to deploy allowlist (default: deploy-manifest.txt).
  --chroot <path>            Chroot path on device (default: /data/local/linux).
  --stage2-service <path>    Stage2 service.sh path on device
                             (default: /data/adb/modules/stage2/service.sh).
  -s, --serial <serial>      adb device serial (passed to adb -s).
  --local-apply <dir>        Extract archive into a local staging chroot <dir> and enforce
                             permissions (for local verification/testing; skips adb).
  -h, --help                 Show this help message.
EOF
}

die() {
  printf '[deploy] ERROR: %s\n' "$1" >&2
  exit 1
}

log() {
  printf '[deploy] %s\n' "$1"
}

is_script_path() {
  case "$1" in
    *.sh|*.py) return 0 ;;
    *) return 1 ;;
  esac
}

# Enforce safe permissions (and uid 0 ownership when running as root) on an
# extracted deck/ tree without modifying existing device-local state files.
# Args: <deck_dir> <manifest_path> [do_chown: 0|1]
enforce_local_permissions() {
  _deck_dir="$1"
  _manifest="$2"
  _do_chown="${3:-0}"

  if [ -L "$_deck_dir" ]; then
    die "deck directory $_deck_dir is a symlink"
  fi
  mkdir -p "$_deck_dir"
  chmod 0755 "$_deck_dir"
  if [ "$_do_chown" = "1" ]; then
    chown 0:0 "$_deck_dir"
  fi

  _log_dir="$_deck_dir/logs"
  if [ -L "$_log_dir" ]; then
    die "log directory $_log_dir is a symlink"
  fi
  mkdir -p "$_log_dir"
  chmod 0700 "$_log_dir"
  if [ "$_do_chown" = "1" ]; then
    chown 0:0 "$_log_dir"
  fi

  while IFS= read -r _line || [ -n "$_line" ]; do
    # Strip leading/trailing whitespace and comments
    _rel=$(printf '%s' "$_line" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
    case "$_rel" in
      ''|'#'*) continue ;;
      deck/*) ;;
      *) continue ;;
    esac

    _sub="${_rel#deck/}"
    _target="$_deck_dir/$_sub"
    if [ ! -f "$_target" ] || [ -L "$_target" ]; then
      die "deployed file missing or symlink: $_target"
    fi

    # Walk parent subdirectories inside $_deck_dir and enforce 0755
    _pdir=$(dirname "$_sub")
    while [ "$_pdir" != "." ] && [ "$_pdir" != "/" ] && [ -n "$_pdir" ]; do
      chmod 0755 "$_deck_dir/$_pdir"
      if [ "$_do_chown" = "1" ]; then
        chown 0:0 "$_deck_dir/$_pdir"
      fi
      _pdir=$(dirname "$_pdir")
    done

    if is_script_path "$_sub"; then
      chmod 0755 "$_target"
    else
      chmod 0644 "$_target"
    fi
    if [ "$_do_chown" = "1" ]; then
      chown 0:0 "$_target"
    fi
  done < "$_manifest"
}

# Build a POSIX ustar archive from the manifest (and optional wheelhouse).
# Args: <archive_path> <manifest_path> <wheelhouse_dir_or_empty>
build_ustar_archive() {
  _archive="$1"
  _manifest="$2"
  _wheelhouse="$3"

  [ -f "$_manifest" ] || die "manifest not found: $_manifest"

  _stage=$(mktemp -d "${TMPDIR:-/tmp}/ghost-deck-stage.XXXXXX") || die "failed to create staging dir"
  # Clean up staging dir on return via explicit rm at end (and trap in main)
  STAGE_CLEANUP_DIR="$_stage"

  _count=0
  while IFS= read -r _line || [ -n "$_line" ]; do
    _rel=$(printf '%s' "$_line" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
    case "$_rel" in
      ''|'#'*) continue ;;
    esac

    case "$_rel" in
      ../*|*/../*|*/..|/*)
        die "unsafe path in manifest: $_rel"
        ;;
      deck/*|boot/*)
        ;;
      *)
        die "manifest path must be under deck/ or boot/: $_rel"
        ;;
    esac

    _src="$REPO_ROOT/$_rel"
    if [ -L "$_src" ]; then
      die "manifest entry must not be a symlink: $_rel"
    fi
    if [ ! -f "$_src" ]; then
      die "manifest entry not found or not a regular file: $_rel"
    fi

    _dst="$_stage/$_rel"
    _dst_dir=$(dirname "$_dst")
    mkdir -p "$_dst_dir"
    cp "$_src" "$_dst"

    if is_script_path "$_rel"; then
      chmod 0755 "$_dst"
    else
      chmod 0644 "$_dst"
    fi
    _count=$((_count + 1))
  done < "$_manifest"

  [ "$_count" -gt 0 ] || die "manifest contains no deployable entries: $_manifest"

  # Normalize staged directory modes (0755)
  find "$_stage" -type d -exec chmod 0755 {} +

  _tar_roots=""
  [ -d "$_stage/deck" ] && _tar_roots="$_tar_roots deck"
  [ -d "$_stage/boot" ] && _tar_roots="$_tar_roots boot"

  if [ -n "$_wheelhouse" ]; then
    [ -d "$_wheelhouse" ] || die "wheelhouse directory not found: $_wheelhouse"
    [ -f "$REQUIREMENTS" ] || die "requirements.txt not found: $REQUIREMENTS"
    mkdir -p "$_stage/wheelhouse"
    chmod 0755 "$_stage/wheelhouse"
    cp "$REQUIREMENTS" "$_stage/wheelhouse/requirements.txt"
    chmod 0644 "$_stage/wheelhouse/requirements.txt"

    _whl_count=0
    for _pkg in "$_wheelhouse"/*.whl "$_wheelhouse"/*.tar.gz "$_wheelhouse"/*.zip; do
      [ -f "$_pkg" ] || continue
      cp "$_pkg" "$_stage/wheelhouse/"
      chmod 0644 "$_stage/wheelhouse/$(basename "$_pkg")"
      _whl_count=$((_whl_count + 1))
    done
    [ "$_whl_count" -gt 0 ] || die "no wheels or source archives found in wheelhouse: $_wheelhouse"
    _tar_roots="$_tar_roots wheelhouse"
    log "Bundled $_whl_count offline package(s) from $_wheelhouse"
  fi

  _archive_dir=$(dirname "$_archive")
  mkdir -p "$_archive_dir"
  _abs_archive=$(CDPATH= cd -- "$_archive_dir" && pwd)/$(basename "$_archive")

  # COPYFILE_DISABLE=1 prevents macOS bsdtar from adding AppleDouble/PAX metadata.
  # --format=ustar is supported by both GNU tar and macOS bsdtar and produces
  # POSIX ustar archives compatible with Android toybox tar.
  # shellcheck disable=SC2086
  (
    cd "$_stage"
    COPYFILE_DISABLE=1 tar --format=ustar -cf "$_abs_archive" $_tar_roots
  )

  rm -rf "$_stage"
  STAGE_CLEANUP_DIR=""

  _bytes=$(wc -c < "$_abs_archive" | tr -d '[:space:]')
  log "Built ustar archive: $_abs_archive ($_count manifest files, ${_bytes} bytes)"
}

adb_cmd() {
  if [ -n "$ADB_SERIAL" ]; then
    adb -s "$ADB_SERIAL" "$@"
  else
    adb "$@"
  fi
}

deploy_to_device() {
  _archive="$1"
  _has_wheelhouse=0
  [ -n "$WHEELHOUSE_DIR" ] && _has_wheelhouse=1

  command -v adb >/dev/null 2>&1 || die "adb not found in PATH"

  log "Pushing archive to $REMOTE_TMP_TAR..."
  adb_cmd push "$_archive" "$REMOTE_TMP_TAR"

  log "Extracting and enforcing ownership/permissions on device..."
  # Build a POSIX sh script executed as root on Android via su -c.
  # Preserves existing device-local state files (rf.db, ha_token, deck_token,
  # xai.key, assets/active.json) by extracting only allowlisted files in place.
  _remote_script="
set -eu
CH='$CHROOT'
TAR='$REMOTE_TMP_TAR'
BOOT_DIR='$BOOT_SERVICE_DIR'
STAGE2_SVC='$STAGE2_SERVICE'
HAS_WHL='$_has_wheelhouse'

[ ! -L \"\$CH\" ] || { echo '[deploy] ERROR: chroot is symlink' >&2; exit 1; }
[ -d \"\$CH\" ] || { echo '[deploy] ERROR: chroot dir missing:' \"\$CH\" >&2; exit 1; }
mkdir -p \"\$CH/root/deck\" \"\$CH/root/deck/logs\"
[ ! -L \"\$CH/root/deck\" ] || { echo '[deploy] ERROR: /root/deck is symlink' >&2; exit 1; }
[ ! -L \"\$CH/root/deck/logs\" ] || { echo '[deploy] ERROR: /root/deck/logs is symlink' >&2; exit 1; }

# Extract deck/ directly into \$CH/root without deleting existing state files
tar -xf \"\$TAR\" -C \"\$CH/root\" deck

# Enforce uid 0 ownership and remove 0022 write bits on /root/deck and /root/deck/logs
chown -R 0:0 \"\$CH/root/deck\"
chmod 0755 \"\$CH/root/deck\"
chmod 0700 \"\$CH/root/deck/logs\"

# Normalize permissions on deployed entries from archive without touching secrets
for _entry in \$(tar -tf \"\$TAR\"); do
  case \"\$_entry\" in
    deck/*/)
      _d=\"\$CH/root/\${_entry%/}\"
      [ -d \"\$_d\" ] && [ ! -L \"\$_d\" ] && { chown 0:0 \"\$_d\"; chmod 0755 \"\$_d\"; }
      ;;
    deck/*.sh|deck/*.py)
      _f=\"\$CH/root/\$_entry\"
      [ -f \"\$_f\" ] && [ ! -L \"\$_f\" ] && { chown 0:0 \"\$_f\"; chmod 0755 \"\$_f\"; }
      ;;
    deck/*)
      _f=\"\$CH/root/\$_entry\"
      if [ -d \"\$_f\" ] && [ ! -L \"\$_f\" ]; then
        chown 0:0 \"\$_f\"; chmod 0755 \"\$_f\"
      elif [ -f \"\$_f\" ] && [ ! -L \"\$_f\" ]; then
        chown 0:0 \"\$_f\"; chmod 0644 \"\$_f\"
      fi
      ;;
  esac
done

# Extract boot hooks into a temp dir and install with 0:0 0755
_btmp=/data/local/tmp/ghost-deck-boot
rm -rf \"\$_btmp\"
mkdir -p \"\$_btmp\"
tar -xf \"\$TAR\" -C \"\$_btmp\" boot
mkdir -p \"\$BOOT_DIR\"
cp \"\$_btmp/boot/99-deck.sh\" \"\$BOOT_DIR/99-deck.sh\"
chown 0:0 \"\$BOOT_DIR/99-deck.sh\"
chmod 0755 \"\$BOOT_DIR/99-deck.sh\"

if [ -d \"\$(dirname \"\$STAGE2_SVC\")\" ]; then
  cp \"\$_btmp/boot/stage2-service.sh\" \"\$STAGE2_SVC\"
  chown 0:0 \"\$STAGE2_SVC\"
  chmod 0755 \"\$STAGE2_SVC\"
fi
rm -rf \"\$_btmp\"

# Optional offline wheelhouse installation inside chroot
if [ \"\$HAS_WHL\" = '1' ]; then
  rm -rf \"\$CH/tmp/ghost-deck-wheelhouse\"
  mkdir -p \"\$CH/tmp/ghost-deck-wheelhouse\"
  tar -xf \"\$TAR\" -C \"\$CH/tmp/ghost-deck-wheelhouse\" wheelhouse
  chroot \"\$CH\" /bin/sh -c 'export PATH=/usr/bin:/bin:/usr/sbin:/sbin; python3 -m pip install --no-index --find-links=/tmp/ghost-deck-wheelhouse/wheelhouse -r /tmp/ghost-deck-wheelhouse/wheelhouse/requirements.txt'
  rm -rf \"\$CH/tmp/ghost-deck-wheelhouse\"
fi

# Verify boot/99-deck.sh and deck/deck_watchdog.sh trust checks
DECK_BOOT_LIB_ONLY=1 . \"\$BOOT_DIR/99-deck.sh\"
verify_chroot_paths \"\$CH\" 0 || { echo \"[deploy] TRUST FAIL (chroot): \$TRUST_ERR\" >&2; exit 1; }
verify_trusted_dir \"\$CH/root/deck/logs\" 0 || { echo \"[deploy] TRUST FAIL (logs): \$TRUST_ERR\" >&2; exit 1; }
verify_trusted_script \"\$CH/root/deck/deck_watchdog.sh\" 0 || { echo \"[deploy] TRUST FAIL (watchdog): \$TRUST_ERR\" >&2; exit 1; }

DECK_WATCHDOG_LIB_ONLY=1 . \"\$CH/root/deck/deck_watchdog.sh\"
for _s in deck_server.py rf_collector.py lte_decode.py usb_pull.py talk_ptt.py; do
  verify_trusted_script \"\$CH/root/deck/\$_s\" 0 || { echo \"[deploy] TRUST FAIL (\$_s): \$TRUST_ERR\" >&2; exit 1; }
done
verify_trusted_script \"\$CH/root/deck/lte/lte_watch.py\" 0 || { echo \"[deploy] TRUST FAIL (lte_watch.py): \$TRUST_ERR\" >&2; exit 1; }

rm -f \"\$TAR\"
echo '[deploy] Device deployment and trust checks succeeded.'
"

  adb_cmd shell "su -c $(printf "'%s'" "$(printf '%s' "$_remote_script" | sed "s/'/'\\\\''/g")")"
}

local_apply_archive() {
  _archive="$1"
  _target_chroot="$2"
  _do_chown=0
  if [ "$(id -u)" = "0" ]; then
    _do_chown=1
  fi

  mkdir -p "$_target_chroot/root/deck" "$_target_chroot/root/deck/logs" "$_target_chroot/boot"
  chmod 0755 "$_target_chroot" "$_target_chroot/root" "$_target_chroot/root/deck" "$_target_chroot/boot"
  chmod 0700 "$_target_chroot/root/deck/logs"

  # Extract deck/ in place (preserving any existing device-local state files)
  tar -xf "$_archive" -C "$_target_chroot/root" deck
  enforce_local_permissions "$_target_chroot/root/deck" "$MANIFEST" "$_do_chown"

  # Extract boot/ hooks
  tar -xf "$_archive" -C "$_target_chroot" boot
  chmod 0755 "$_target_chroot/boot/99-deck.sh" "$_target_chroot/boot/stage2-service.sh"
  if [ "$_do_chown" = "1" ]; then
    chown 0:0 "$_target_chroot/boot/99-deck.sh" "$_target_chroot/boot/stage2-service.sh"
  fi

  log "Local apply complete at $_target_chroot (chown=$_do_chown)"
}

STAGE_CLEANUP_DIR=""
TEMP_ARCHIVE=""
cleanup() {
  if [ -n "$STAGE_CLEANUP_DIR" ]; then
    rm -rf "$STAGE_CLEANUP_DIR"
  fi
  if [ -n "$TEMP_ARCHIVE" ]; then
    rm -f "$TEMP_ARCHIVE"
  fi
}

main() {
  trap cleanup EXIT INT TERM

  while [ $# -gt 0 ]; do
    case "$1" in
      --dry-run)
        DRY_RUN=1
        shift
        ;;
      -o|--output)
        [ $# -ge 2 ] || die "missing argument for $1"
        OUTPUT_ARCHIVE="$2"
        shift 2
        ;;
      --wheelhouse)
        [ $# -ge 2 ] || die "missing argument for $1"
        WHEELHOUSE_DIR="$2"
        shift 2
        ;;
      --manifest)
        [ $# -ge 2 ] || die "missing argument for $1"
        MANIFEST="$2"
        shift 2
        ;;
      --chroot)
        [ $# -ge 2 ] || die "missing argument for $1"
        CHROOT="$2"
        shift 2
        ;;
      --stage2-service)
        [ $# -ge 2 ] || die "missing argument for $1"
        STAGE2_SERVICE="$2"
        shift 2
        ;;
      -s|--serial)
        [ $# -ge 2 ] || die "missing argument for $1"
        ADB_SERIAL="$2"
        shift 2
        ;;
      --local-apply)
        [ $# -ge 2 ] || die "missing argument for $1"
        LOCAL_APPLY_DIR="$2"
        shift 2
        ;;
      -h|--help)
        usage
        exit 0
        ;;
      *)
        die "unknown option: $1 (use --help for usage)"
        ;;
    esac
  done

  if [ -n "$OUTPUT_ARCHIVE" ]; then
    _archive="$OUTPUT_ARCHIVE"
  elif [ "$DRY_RUN" = "1" ]; then
    _archive="${TMPDIR:-/tmp}/ghost-deck-deploy.tar"
  else
    TEMP_ARCHIVE=$(mktemp "${TMPDIR:-/tmp}/ghost-deck-deploy.XXXXXX.tar") || die "failed to create temp archive path"
    _archive="$TEMP_ARCHIVE"
  fi

  build_ustar_archive "$_archive" "$MANIFEST" "$WHEELHOUSE_DIR"

  if [ -n "$LOCAL_APPLY_DIR" ]; then
    local_apply_archive "$_archive" "$LOCAL_APPLY_DIR"
  fi

  if [ "$DRY_RUN" = "1" ] || [ -n "$LOCAL_APPLY_DIR" ]; then
    log "Dry-run/local mode complete; skipping adb device push."
    exit 0
  fi

  deploy_to_device "$_archive"
}

if [ "${DEPLOY_LIB_ONLY:-0}" != "1" ]; then
  main "$@"
fi
