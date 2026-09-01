#!/bin/bash
set -euo pipefail

: "${VPN_TYPE:?VPN_TYPE must be set: 'checkpoint' or 'forticlient'}"

PROXY_ALLOW_CIDR="${PROXY_ALLOW_CIDR:-127.0.0.1/32}"

# Load secrets from files if present (Docker secrets mount at /run/secrets/)
[ -f /run/secrets/checkpoint_vpn_password ] && export CHECKPOINT_VPN_PASSWORD=$(cat /run/secrets/checkpoint_vpn_password)
[ -f /run/secrets/forti_vpn_password ]      && export FORTI_VPN_PASSWORD=$(cat /run/secrets/forti_vpn_password)
[ -f /run/secrets/checkpoint_vpn_totp_secret ] && export CHECKPOINT_VPN_TOTP_SECRET=$(cat /run/secrets/checkpoint_vpn_totp_secret)

# ── DNS plumbing ────────────────────────────────────────────────────────────
# dnsmasq becomes the container's resolver so Dante and tinyproxy resolve
# internal names through the tunnel's servers. Snapshot Docker's resolver
# first — dnsmasq uses it as upstream, and pointing it back at
# /etc/resolv.conf once we own that file would loop.
[ -f /run/resolv.conf.orig ] || cp /etc/resolv.conf /run/resolv.conf.orig
: > /run/dnsmasq-servers.conf
{
    grep -E '^(search|domain)[[:space:]]' /run/resolv.conf.orig || true
    echo "nameserver 127.0.0.1"
} > /run/resolv.conf.managed

# ── per-VPN setup ───────────────────────────────────────────────────────────
case "$VPN_TYPE" in

  checkpoint)
    : "${CHECKPOINT_VPN_SERVER:?CHECKPOINT_VPN_SERVER required}"
    : "${CHECKPOINT_VPN_USER:?CHECKPOINT_VPN_USER required}"
    VPN_IFACE="${CHECKPOINT_VPN_IFACE:-snx-tun}"
    VPN_HEALTH_IP="${CHECKPOINT_VPN_HEALTH_IP:-10.226.0.5}"
    VPN_DNS_PROBE="${CHECKPOINT_VPN_DNS_PROBE:-}"
    PROCWATCH_TEMPLATE=/config/procwatch-checkpoint.yaml

    # NOTE: base64 here is what snx-rs.conf expects — it is encoding, not
    # encryption. Anyone who can read the file can read the password.
    _PASS_B64=""
    [ -n "${CHECKPOINT_VPN_PASSWORD:-}" ] && _PASS_B64=$(printf '%s' "$CHECKPOINT_VPN_PASSWORD" | base64)
    umask 077
    cat > /root/.config/snx-rs/snx-rs.conf <<CONF
login-type=${CHECKPOINT_VPN_LOGIN_TYPE:-vpn_Indeed}
user-name=${CHECKPOINT_VPN_USER}
${_PASS_B64:+password=${_PASS_B64}}
server-name=${CHECKPOINT_VPN_SERVER}
ignore-server-cert=${CHECKPOINT_VPN_IGNORE_CERT:-true}
log-level=warning
tunnel-type=${CHECKPOINT_VPN_TUNNEL_TYPE:-ssl}
no-dns=true
CONF
    umask 022

    # snx-rs daemon in command mode (snxctl talks to it)
    snx-rs --mode command --config-file /root/.config/snx-rs/snx-rs.conf &
    ;;

  forticlient)
    : "${FORTI_VPN_HOST:?FORTI_VPN_HOST required}"
    : "${FORTI_VPN_USER:?FORTI_VPN_USER required}"
    : "${FORTI_VPN_PASSWORD:?FORTI_VPN_PASSWORD required}"
    VPN_IFACE="${FORTI_VPN_IFACE:-ppp0}"
    VPN_HEALTH_IP="${FORTI_VPN_HEALTH_IP:-8.8.8.8}"
    VPN_DNS_PROBE="${FORTI_VPN_DNS_PROBE:-}"
    PROCWATCH_TEMPLATE=/config/procwatch-forticlient.yaml
    ;;

  *)
    echo "ERROR: VPN_TYPE must be 'checkpoint' or 'forticlient', got: $VPN_TYPE" >&2
    exit 1
    ;;
esac

# ── render runtime configs (templates under /config are never modified) ─────

# ProcWatch: iface, health target, and the DNS readiness probe. With no probe
# host configured, drop that probe rather than blocking the link on it.
sed -e "s/__VPN_HEALTH_IP__/${VPN_HEALTH_IP}/g" \
    -e "s/__VPN_IFACE__/${VPN_IFACE}/g" \
    "$PROCWATCH_TEMPLATE" > /run/procwatch.yaml
if [ -n "$VPN_DNS_PROBE" ]; then
    sed -i "s/__VPN_DNS_PROBE__/${VPN_DNS_PROBE}/g" /run/procwatch.yaml
else
    sed -i '/__VPN_DNS_PROBE__/d' /run/procwatch.yaml
    echo "note: no *_VPN_DNS_PROBE set — skipping the internal-DNS readiness probe"
fi
export PROCWATCH_CONFIG=/run/procwatch.yaml

# Proxy ACLs from a single source of truth.
render_acl() {
    local template="$1" output="$2" kind="$3" acl=/run/acl.$3.txt
    : > "$acl"
    local IFS=','
    for cidr in $PROXY_ALLOW_CIDR; do
        cidr="$(echo "$cidr" | tr -d '[:space:]')"
        [ -n "$cidr" ] || continue
        if [ "$kind" = dante ]; then
            printf 'client pass {\n    from: %s to: 0.0.0.0/0\n    log: error\n}\n' "$cidr" >> "$acl"
            printf 'socks pass {\n    from: %s to: 0.0.0.0/0\n    log: error\n}\n' "$cidr" >> "$acl"
        else
            printf 'Allow %s\n' "$cidr" >> "$acl"
        fi
    done
    awk -v aclfile="$acl" '
        /__PROXY_ACL__/ { while ((getline line < aclfile) > 0) print line; next }
        { print }
    ' "$template" > "$output"
}

sed "s/^external: .*/external: ${VPN_IFACE}/" /config/danted.conf > /run/danted.tmpl
render_acl /run/danted.tmpl    /run/danted.conf    dante
render_acl /config/tinyproxy.conf /run/tinyproxy.conf tinyproxy
rm -f /run/danted.tmpl
echo "proxy ACL: ${PROXY_ALLOW_CIDR}"

mkdir -p /run/tinyproxy /var/log/tinyproxy
chown tinyproxy:tinyproxy /run/tinyproxy /var/log/tinyproxy 2>/dev/null || true

# ── resolver ────────────────────────────────────────────────────────────────
# Keep it supervised: once /etc/resolv.conf points at 127.0.0.1, a dead dnsmasq
# means no DNS at all in this container.
(
    while true; do
        dnsmasq --conf-file=/config/dnsmasq.conf --keep-in-foreground
        echo "WARNING: dnsmasq exited — restarting in 2s" >&2
        sleep 2
    done
) &

dns_up=0
for _ in $(seq 1 20); do
    if dig +time=1 +tries=1 @127.0.0.1 localhost >/dev/null 2>&1; then
        dns_up=1
        break
    fi
    sleep 0.25
done

if [ "$dns_up" = 1 ]; then
    cat /run/resolv.conf.managed > /etc/resolv.conf
    echo "resolver: dnsmasq on 127.0.0.1 (upstream from /run/resolv.conf.orig)"
else
    echo "WARNING: dnsmasq is not answering — leaving /etc/resolv.conf as Docker set it" >&2
fi

# Dante and tinyproxy are no longer started here: ProcWatch owns them and only
# runs them while the tunnel is up. See `proxies:` in the procwatch template.
if [ "${START_PROXIES:-1}" != "1" ]; then
    echo "START_PROXIES=0 — stripping proxies from the ProcWatch config"
    sed -i '/^proxies:/,/^host:/{/^host:/!d}' /run/procwatch.yaml
fi

cd /opt/procwatch && exec .venv/bin/python main.py
