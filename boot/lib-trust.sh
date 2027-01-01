#!/system/bin/sh
# lib-trust.sh - Canonical POSIX shell trust verification library for ghost-deck.
#
# Shared across early-boot overlay.d, Magisk post-fs-data.d/service.d hooks,
# stage2-service.sh, and chroot deck/ scripts.
#
# Strict POSIX sh: compatible with Android mksh (/system/bin/sh), dash, and bash.
# Never uses leading-zero octal arithmetic in $(( ... )) (mksh treats 0755 as
# base-10 in arithmetic expansion unless set -o posix is active).

TRUST_ERR="${TRUST_ERR:-}"

# Portable lstat helpers supporting Toybox, BusyBox, GNU coreutils (-c) and BSD (-f).
# Uses lstat semantics (does not follow symlinks). Fails closed on unexpected output.
get_uid() {
  _lt_path="$1"
  _lt_out=$(stat -c '%u' "$_lt_path" 2>/dev/null) || _lt_out=$(stat -f '%u' "$_lt_path" 2>/dev/null) || return 1
  case "$_lt_out" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_lt_out"
}

get_gid() {
  _lt_path="$1"
  _lt_out=$(stat -c '%g' "$_lt_path" 2>/dev/null) || _lt_out=$(stat -f '%g' "$_lt_path" 2>/dev/null) || return 1
  case "$_lt_out" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_lt_out"
}

get_mode() {
  _lt_path="$1"
  _lt_out=$(stat -c '%a' "$_lt_path" 2>/dev/null) || _lt_out=$(stat -f '%Lp' "$_lt_path" 2>/dev/null) || return 1
  case "$_lt_out" in
    ''|*[!0-7]*) return 1 ;;
  esac
  printf '%s\n' "$_lt_out"
}

# Returns 0 (true / unsafe) if an octal mode string has group-write (0020) or
# world-write (0002) bits set, or if the mode string is empty/non-octal (fail-closed).
# Returns 1 (false / safe) if neither group-write nor world-write bit is set.
mode_has_group_or_world_write() {
  _lt_mode="$1"
  case "$_lt_mode" in
    ''|*[!0-7]*) return 0 ;;
  esac
  case "00$_lt_mode" in
    *[2367]?|*[2367]) return 0 ;;
  esac
  return 1
}

# Check whether a numeric UID is present in a whitespace-separated allowlist
# of numeric UIDs (also accepts a single numeric UID). Fails closed on empty,
# whitespace-only, or non-numeric inputs.
uid_in_list() {
  _lt_uid="$1"
  _lt_allowed="$2"
  case "$_lt_uid" in
    ''|*[!0-9]*) return 1 ;;
  esac
  case "$_lt_allowed" in
    ''|*[!0-9[:space:]]*) return 1 ;;
  esac
  _lt_seen=0
  _lt_matched=0
  for _lt_cand in $_lt_allowed; do
    case "$_lt_cand" in
      ''|*[!0-9]*) return 1 ;;
    esac
    _lt_seen=1
    if [ "$_lt_uid" = "$_lt_cand" ]; then
      _lt_matched=1
    fi
  done
  [ "$_lt_seen" -eq 1 ] && [ "$_lt_matched" -eq 1 ]
}

# Verify a directory is not a symlink, exists as a directory, is owned by an
# allowed UID (default 0), and is neither group-writable nor world-writable.
verify_trusted_dir() {
  _lt_dir="$1"
  _lt_expected="${2:-0}"
  TRUST_ERR=""

  if [ -z "$_lt_dir" ]; then
    TRUST_ERR="empty directory path"
    return 1
  fi
  while [ "$_lt_dir" != "/" ]; do
    case "$_lt_dir" in
      */) _lt_dir="${_lt_dir%/}" ;;
      *) break ;;
    esac
  done
  if [ -L "$_lt_dir" ]; then
    TRUST_ERR="directory $_lt_dir is a symlink"
    return 1
  fi
  if [ ! -d "$_lt_dir" ]; then
    TRUST_ERR="directory $_lt_dir does not exist"
    return 1
  fi

  _lt_uid=$(get_uid "$_lt_dir") || {
    TRUST_ERR="failed to stat uid for directory $_lt_dir"
    return 1
  }
  if ! uid_in_list "$_lt_uid" "$_lt_expected"; then
    TRUST_ERR="directory $_lt_dir owned by uid $_lt_uid (expected $_lt_expected)"
    return 1
  fi

  _lt_mode=$(get_mode "$_lt_dir") || {
    TRUST_ERR="failed to stat mode for directory $_lt_dir"
    return 1
  }
  if mode_has_group_or_world_write "$_lt_mode"; then
    TRUST_ERR="directory $_lt_dir has unsafe mode $_lt_mode (group/world-writable)"
    return 1
  fi

  return 0
}

# Verify a regular file and its parent directory are not symlinks, both are owned
# by an allowed UID (default 0), and neither is group-writable or world-writable.
# Optional $3 overrides the object label in TRUST_ERR (default: "file").
# Optional $4=1 requires an absolute path (starting with /).
verify_trusted_file() {
  _lt_file="$1"
  _lt_expected="${2:-0}"
  _lt_label="${3:-file}"
  _lt_require_abs="${4:-0}"
  TRUST_ERR=""

  if [ -z "$_lt_file" ]; then
    TRUST_ERR="empty $_lt_label path"
    return 1
  fi
  if [ "$_lt_require_abs" = "1" ]; then
    case "$_lt_file" in
      /*) ;;
      *)
        TRUST_ERR="$_lt_label $_lt_file is not an absolute path"
        return 1
        ;;
    esac
  fi

  _lt_parent=$(dirname "$_lt_file")
  if ! verify_trusted_dir "$_lt_parent" "$_lt_expected"; then
    TRUST_ERR="parent $TRUST_ERR"
    return 1
  fi

  if [ -L "$_lt_file" ]; then
    TRUST_ERR="$_lt_label $_lt_file is a symlink"
    return 1
  fi
  if [ ! -f "$_lt_file" ]; then
    TRUST_ERR="$_lt_label $_lt_file is not a regular file"
    return 1
  fi

  _lt_uid=$(get_uid "$_lt_file") || {
    TRUST_ERR="failed to stat uid for $_lt_label $_lt_file"
    return 1
  }
  if ! uid_in_list "$_lt_uid" "$_lt_expected"; then
    TRUST_ERR="$_lt_label $_lt_file owned by uid $_lt_uid (expected $_lt_expected)"
    return 1
  fi

  _lt_mode=$(get_mode "$_lt_file") || {
    TRUST_ERR="failed to stat mode for $_lt_label $_lt_file"
    return 1
  }
  if mode_has_group_or_world_write "$_lt_mode"; then
    TRUST_ERR="$_lt_label $_lt_file has unsafe mode $_lt_mode (group/world-writable)"
    return 1
  fi

  return 0
}

# Verify a log or optional target file path (and its parent directory, unless
# $4 is "none") is safe to write/append to. Allows non-existent target files,
# rejects symlinks (including dangling symlinks), non-regular files, untrusted
# UIDs, and group/world-writable modes.
# Optional $3 overrides the object label in TRUST_ERR (default: "log").
# Optional $4 overrides the parent error prefix (default: "log parent"; "none" skips parent check).
verify_trusted_log() {
  _lt_log="$1"
  _lt_expected="${2:-0}"
  _lt_label="${3:-log}"
  _lt_parent_prefix="${4-log parent}"
  TRUST_ERR=""

  if [ -z "$_lt_log" ]; then
    TRUST_ERR="empty $_lt_label path"
    return 1
  fi

  if [ "$_lt_parent_prefix" != "none" ]; then
    _lt_parent=$(dirname "$_lt_log")
    if ! verify_trusted_dir "$_lt_parent" "$_lt_expected"; then
      if [ -n "$_lt_parent_prefix" ]; then
        TRUST_ERR="$_lt_parent_prefix $TRUST_ERR"
      fi
      return 1
    fi
  fi

  if [ -L "$_lt_log" ]; then
    TRUST_ERR="$_lt_label $_lt_log is a symlink"
    return 1
  fi

  if [ -e "$_lt_log" ]; then
    if [ ! -f "$_lt_log" ]; then
      TRUST_ERR="$_lt_label $_lt_log is not a regular file"
      return 1
    fi
    _lt_uid=$(get_uid "$_lt_log") || {
      TRUST_ERR="failed to stat uid for $_lt_label $_lt_log"
      return 1
    }
    if ! uid_in_list "$_lt_uid" "$_lt_expected"; then
      TRUST_ERR="$_lt_label $_lt_log owned by uid $_lt_uid (expected $_lt_expected)"
      return 1
    fi
    _lt_mode=$(get_mode "$_lt_log") || {
      TRUST_ERR="failed to stat mode for $_lt_label $_lt_log"
      return 1
    }
    if mode_has_group_or_world_write "$_lt_mode"; then
      TRUST_ERR="$_lt_label $_lt_log has unsafe mode $_lt_mode (group/world-writable)"
      return 1
    fi
  fi

  return 0
}
