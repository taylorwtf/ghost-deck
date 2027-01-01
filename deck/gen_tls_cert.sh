#!/bin/sh
# gen_tls_cert.sh - Offline self-signed TLS certificate generator for Ghost Deck.
# Generates a PEM certificate and 0600 private key with Subject Alternative Names
# for loopback, tablet IP, and hostname without any external CA or network calls.
set -eu

OUT_DIR="/root/deck/tls"
TABLET_IP=""
TABLET_HOST=""
DAYS="825"

usage() {
  cat <<'EOF'
Usage: gen_tls_cert.sh [options]

Options:
  --ip <ipv4-or-ipv6>   Tablet LAN IP to include in SAN (optional)
  --host <hostname>     Tablet hostname to include in SAN (optional)
  --out-dir <dir>       Output directory (default: /root/deck/tls)
  --days <days>         Certificate validity in days (default: 825)
  -h, --help            Show this help message

Outputs:
  <out-dir>/deck.crt    PEM certificate (0644)
  <out-dir>/deck.key    PEM private key (0600)
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --ip)
      [ "$#" -ge 2 ] || { echo "Missing value for --ip" >&2; exit 2; }
      TABLET_IP="$2"
      shift 2
      ;;
    --host)
      [ "$#" -ge 2 ] || { echo "Missing value for --host" >&2; exit 2; }
      TABLET_HOST="$2"
      shift 2
      ;;
    --out-dir)
      [ "$#" -ge 2 ] || { echo "Missing value for --out-dir" >&2; exit 2; }
      OUT_DIR="$2"
      shift 2
      ;;
    --days)
      [ "$#" -ge 2 ] || { echo "Missing value for --days" >&2; exit 2; }
      DAYS="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if ! command -v openssl >/dev/null 2>&1; then
  echo "openssl is required to generate an offline TLS certificate" >&2
  exit 1
fi

case "$DAYS" in
  ''|*[!0-9]*)
    echo "Invalid --days value: $DAYS" >&2
    exit 2
    ;;
esac

if [ -z "$TABLET_HOST" ]; then
  TABLET_HOST="$(hostname 2>/dev/null || echo ghost-deck)"
fi

mkdir -p "$OUT_DIR"
CERT_PATH="$OUT_DIR/deck.crt"
KEY_PATH="$OUT_DIR/deck.key"

TMP_CNF="$(mktemp "${TMPDIR:-/tmp}/deck_tls_XXXXXX.cnf")"
trap 'rm -f "$TMP_CNF"' EXIT HUP INT TERM

CN="${TABLET_HOST:-ghost-deck}"
if [ -n "$TABLET_IP" ]; then
  CN="$TABLET_IP"
fi

{
  printf '[req]\n'
  printf 'default_bits = 2048\n'
  printf 'prompt = no\n'
  printf 'default_md = sha256\n'
  printf 'x509_extensions = v3_req\n'
  printf 'distinguished_name = dn\n\n'
  printf '[dn]\n'
  printf 'CN = %s\n\n' "$CN"
  printf '[v3_req]\n'
  printf 'basicConstraints = CA:FALSE\n'
  printf 'keyUsage = digitalSignature, keyEncipherment\n'
  printf 'extendedKeyUsage = serverAuth\n'
  printf 'subjectAltName = @alt_names\n\n'
  printf '[alt_names]\n'
  printf 'DNS.1 = localhost\n'
  dns_idx=2
  if [ -n "$TABLET_HOST" ] && [ "$TABLET_HOST" != "localhost" ]; then
    printf 'DNS.%s = %s\n' "$dns_idx" "$TABLET_HOST"
    dns_idx=$((dns_idx + 1))
    case "$TABLET_HOST" in
      *.*) ;;
      *)
        printf 'DNS.%s = %s.local\n' "$dns_idx" "$TABLET_HOST"
        ;;
    esac
  fi
  printf 'IP.1 = 127.0.0.1\n'
  if [ -n "$TABLET_IP" ] && [ "$TABLET_IP" != "127.0.0.1" ]; then
    printf 'IP.2 = %s\n' "$TABLET_IP"
  fi
} > "$TMP_CNF"

(
  umask 077
  openssl req -x509 -newkey rsa:2048 -nodes -sha256 \
    -days "$DAYS" \
    -keyout "$KEY_PATH" \
    -out "$CERT_PATH" \
    -config "$TMP_CNF" >/dev/null 2>&1
)

chmod 600 "$KEY_PATH"
chmod 644 "$CERT_PATH"

echo "Generated offline TLS certificate:"
echo "  DECK_TLS_CERT=$CERT_PATH"
echo "  DECK_TLS_KEY=$KEY_PATH"
