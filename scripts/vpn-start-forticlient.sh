#!/bin/bash
set -euo pipefail

: "${FORTI_VPN_HOST:?FORTI_VPN_HOST required}"
: "${FORTI_VPN_USER:?FORTI_VPN_USER required}"
: "${FORTI_VPN_PASSWORD:?FORTI_VPN_PASSWORD required}"

COOKIE_IMAGE="${FORTI_COOKIE_IMAGE:-yvlasov/forti-cookie}"
PASS_FILE=""

cleanup() { [ -z "$PASS_FILE" ] || rm -f "$PASS_FILE"; }
trap cleanup EXIT

# forti-cookie reads /run/secrets/vpn_password before falling back to the env
# var. Prefer the file: `docker run -e` puts the password in `docker inspect`
# and `ps aux` on the host. The bind source is resolved by the host daemon, so
# FORTI_SECRET_XFER_DIR must be mounted at the same path on both sides.
XFER_DIR="${FORTI_SECRET_XFER_DIR:-}"
if [ -n "$XFER_DIR" ] && mkdir -p "$XFER_DIR" 2>/dev/null && [ -w "$XFER_DIR" ]; then
    PASS_FILE="$(mktemp "${XFER_DIR%/}/forti-pass.XXXXXXXX")"
    chmod 600 "$PASS_FILE"
    printf '%s' "$FORTI_VPN_PASSWORD" > "$PASS_FILE"
    COOKIE_ARGS=(-v "${PASS_FILE}:/run/secrets/vpn_password:ro")
else
    echo "WARNING: FORTI_SECRET_XFER_DIR unset or not writable — passing the" \
         "password via -e, which exposes it in 'docker inspect' on the host" >&2
    COOKIE_ARGS=(-e "FORTI_VPN_PASSWORD=${FORTI_VPN_PASSWORD}")
fi

echo "requesting SVPNCOOKIE via ${COOKIE_IMAGE} — approve the push on your phone"
OUTPUT="$(docker run --rm \
    "${COOKIE_ARGS[@]}" \
    -e "FORTI_VPN_HOST=${FORTI_VPN_HOST}" \
    -e "FORTI_VPN_USER=${FORTI_VPN_USER}" \
    "${COOKIE_IMAGE}")" || {
        echo "ERROR: forti-cookie failed"
        exit 1
    }

cleanup
PASS_FILE=""

COOKIE=$(echo "$OUTPUT" | sed -n 's/^FORTI_VPN_COOKIE=//p')
[ -n "$COOKIE" ] || { echo "ERROR: cookie not found in forti-cookie output (full output suppressed — may contain secrets)"; exit 1; }
echo "cookie obtained"

# DNS is handled by our dnsmasq — stop openfortivpn from rewriting resolv.conf.
# Override FORTI_VPN_DNS_ARGS if your openfortivpn build lacks these flags.
read -ra DNS_ARGS <<< "${FORTI_VPN_DNS_ARGS:---set-dns=0 --pppd-no-peerdns}"

# DNS is applied by ProcWatch when the health check turns OK, not here.

# FORTI_VPN_DEBUG=1 raises openfortivpn verbosity (parity with CHECKPOINT_VPN_DEBUG).
VERBOSE_ARGS=()
[ "${FORTI_VPN_DEBUG:-0}" = "1" ] && VERBOSE_ARGS+=(-v)

exec openfortivpn "${FORTI_VPN_HOST}:${FORTI_VPN_PORT:-443}" \
    --username="${FORTI_VPN_USER}" \
    --cookie="${COOKIE}" \
    "${DNS_ARGS[@]}" \
    "${VERBOSE_ARGS[@]}" \
    ${FORTI_VPN_TRUSTED_CERT:+--trusted-cert="${FORTI_VPN_TRUSTED_CERT}"}
