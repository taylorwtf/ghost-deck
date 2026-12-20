#!/bin/sh
# gen_tls_cert.sh - Offline self-signed TLS certificate generator for Ghost Deck.
# Generates a PEM certificate and 0600 private key with Subject Alternative Names
# for the tablet IP and hostname. Requires only local OpenSSL; makes zero network calls.
set -eu

CERT_PATH="${DECK_TLS_CERT:-/root/deck/tls/deck.crt}"
KEY_PATH="${DECK_TLS_KEY:-/root/deck/tls/deck.key}"
DAYS="825"
FORCE="0"
IPS=""
HOSTS=""

usage() {
  cat <<'EOF'
Usage: gen_tls_cert.sh [options]

Options:
  --ip <ip>         Add an IPv4/IPv6 Subject Alternative Name (repeatable)
  --host <name>     Add a DNS hostname Subject Alternative Name (repeatable)
  --cert <path>     Output certificate PEM path (default: $DECK_TLS_CERT or /root/deck/tls/deck.crt)
  --key <path>      Output private key PEM path (default: $DECK_TLS_KEY or /root/deck/tls/deck.key)
  --days <days>     Certificate validity in days (default: 825)
  --force           Overwrite existing certificate/key files
  -h, --help        Show this help message
EOF
}

add_item() {
  _list="$1"
  _val="$2"
  [ -n "$_val" ] || return 0
  case " $_list " in
    *" $_val "*) printf '%s' "$_list" ;;
    *)
      if [ -n "$_list" ]; then
        printf '%s %s' "$_list" "$_val"
      else
        printf '%s' "$_val"
      fi
      ;;
  esac
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --ip)
      [ "$#" -ge 2 ] || { echo "Missing value for --ip" >&2; exit 2; }
      IPS=$(add_item "$IPS" "$2")
      shift 2
      ;;
    --host|--dns)
      [ "$#" -ge 2 ] || { echo "Missing value for $1" >&2; exit 2; }
      HOSTS=$(add_item "$HOSTS" "$2")
      shift 2
      ;;
    --cert)
      [ "$#" -ge 2 ] || { echo "Missing value for --cert" >&2; exit 2; }
      CERT_PATH="$2"
      shift 2
      ;;
    --key)
      [ "$#" -ge 2 ] || { echo "Missing value for --key" >&2; exit 2; }
      KEY_PATH="$2"
      shift 2
      ;;
    --days)
      [ "$#" -ge 2 ] || { echo "Missing value for --days" >&2; exit 2; }
      DAYS="$2"
      shift 2
      ;;
    --force)
      FORCE="1"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if ! command -v openssl >/dev/null 2>&1; then
  echo "openssl is required to generate offline TLS certificates" >&2
  exit 1
fi

if [ "$FORCE" != "1" ] && { [ -e "$CERT_PATH" ] || [ -e "$KEY_PATH" ]; }; then
  echo "Refusing to overwrite existing TLS files ($CERT_PATH / $KEY_PATH). Pass --force to replace." >&2
  exit 1
fi

# Always include loopback SANs; auto-detect hostname and primary LAN IP if available.
IPS=$(add_item "$IPS" "127.0.0.1")
HOSTS=$(add_item "$HOSTS" "localhost")

AUTO_HOST=$(hostname 2>/dev/null || true)
if [ -n "$AUTO_HOST" ]; then
  HOSTS=$(add_item "$HOSTS" "$AUTO_HOST")
fi

if command -v ip >/dev/null 2>&1; then
  for _addr in $(ip -o -4 addr show scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1); do
    IPS=$(add_item "$IPS" "$_addr")
  done
fi

CN="ghost-deck"
for _h in $HOSTS; do
  if [ "$_h" != "localhost" ]; then
    CN="$_h"
    break
  fi
done

CERT_DIR=$(dirname "$CERT_PATH")
KEY_DIR=$(dirname "$KEY_PATH")
mkdir -p "$CERT_DIR" "$KEY_DIR"

TMP_CNF=$(mktemp "${TMPDIR:-/tmp}/deck_tls_XXXXXX.cnf")
cleanup() {
  rm -f "$TMP_CNF"
}
trap cleanup EXIT INT TERM

{
  cat <<EOF
[req]
default_bits = 2048
prompt = no
default_md = sha256
distinguished_name = dn
x509_extensions = v3_ext

[dn]
CN = $CN

[v3_ext]
basicConstraints = CA:FALSE
keyUsage = digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = @alt_names

[alt_names]
EOF
  _idx=1
  for _h in $HOSTS; do
    printf 'DNS.%d = %s\n' "$_idx" "$_h"
    _idx=$((_idx + 1))
  done
  _idx=1
  for _ip in $IPS; do
    printf 'IP.%d = %s\n' "$_idx" "$_ip"
    _idx=$((_idx + 1))
  done
} > "$TMP_CNF"

umask 077
openssl req -x509 -nodes -newkey rsa:2048 \
  -days "$DAYS" \
  -keyout "$KEY_PATH" \
  -out "$CERT_PATH" \
  -config "$TMP_CNF" >/dev/null 2>&1

chmod 0600 "$KEY_PATH"
chmod 0644 "$CERT_PATH"

printf 'Generated offline TLS certificate:\n'
printf '  DECK_TLS_CERT=%s\n' "$CERT_PATH"
printf '  DECK_TLS_KEY=%s\n' "$KEY_PATH"
