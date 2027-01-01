#!/bin/sh
# Offline self-signed TLS certificate generator for Ghost Deck chroot proxy.
# No ACME or external network calls — runs purely via local openssl.
set -eu

TLS_DIR="${TLS_DIR:-/root/deck/tls}"
CERT_PATH="${CERT_PATH:-$TLS_DIR/deck.crt}"
KEY_PATH="${KEY_PATH:-$TLS_DIR/deck.key}"
DAYS="${DAYS:-825}"
LAN_IP="${1:-${DECK_LAN_IP:-}}"
HOSTNAME_SAN="${2:-${DECK_HOSTNAME:-ghost-deck.local}}"

umask 077
mkdir -p "$TLS_DIR"
chmod 700 "$TLS_DIR"

SAN="DNS:localhost,DNS:${HOSTNAME_SAN},IP:127.0.0.1"
if [ -n "$LAN_IP" ]; then
  SAN="${SAN},IP:${LAN_IP}"
fi

TMP_CONF=$(mktemp "${TMPDIR:-/tmp}/deck_openssl.XXXXXX")
trap 'rm -f "$TMP_CONF"' EXIT INT TERM

cat > "$TMP_CONF" <<EOF
[req]
default_bits = 2048
prompt = no
default_md = sha256
distinguished_name = dn
x509_extensions = v3_req

[dn]
CN = ${HOSTNAME_SAN}

[v3_req]
basicConstraints = CA:FALSE
keyUsage = digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = ${SAN}
EOF

openssl req -x509 -nodes -newkey rsa:2048 \
  -days "$DAYS" \
  -keyout "$KEY_PATH" \
  -out "$CERT_PATH" \
  -config "$TMP_CONF" >/dev/null 2>&1

chmod 600 "$KEY_PATH"
chmod 644 "$CERT_PATH"
printf 'Generated offline TLS cert: %s (key: %s, SAN: %s)\n' "$CERT_PATH" "$KEY_PATH" "$SAN"
