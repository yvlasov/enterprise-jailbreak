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
# first — it becomes /etc/resolv.conf.managed (the container's resolv.conf);
# dnsmasq's upstream is set from UPSTREAM_DNS (default 8.8.8.8) in the
# dnsmasq.conf template, not from the snapshot. Pointing dnsmasq back at
# /etc/resolv.conf once we own that file would loop.
[ -f /run/resolv.conf.orig ] || cp /etc/resolv.conf /run/resolv.conf.orig
: > /run/dnsmasq-servers.conf
{
    grep -E '^(search|domain)[[:space:]]' /run/resolv.conf.orig || true
    echo "nameserver 127.0.0.1"
} > /run/resolv.conf.managed

# ── writable /proc/sys ──────────────────────────────────────────────────────
# VPN clients set per-interface sysctls on their tunnel device. Docker mounts
# /proc/sys read-only, so the tunnel establishes, the device is created, and the
# client then tears it all down with "Read-only file system (os error 30)" —
# which looks like a gateway or network fault, not a container permission.
if ! (_v=$(cat /proc/sys/net/ipv4/conf/all/log_martians 2>/dev/null) && echo "$_v" > /proc/sys/net/ipv4/conf/all/log_martians 2>/dev/null); then
    echo "WARNING: /proc/sys is read-only — the VPN client will fail to configure" >&2
    echo "         its tunnel device and the connection will drop after auth." >&2
    echo "         Add to the service:  security_opt: [\"systempaths=unconfined\"]" >&2
    echo "         or run with:         --security-opt systempaths=unconfined" >&2
fi

# ── per-VPN setup ───────────────────────────────────────────────────────────
case "$VPN_TYPE" in

  checkpoint)
    : "${CHECKPOINT_VPN_SERVER:?CHECKPOINT_VPN_SERVER required}"
    : "${CHECKPOINT_VPN_USER:?CHECKPOINT_VPN_USER required}"
    VPN_IFACE="${CHECKPOINT_VPN_IFACE:-snx-tun}"
    # No default: the health target is site-specific. The probe selection
    # below fails fast with a clear error if the chosen mode needs it.
    VPN_HEALTH_IP="${CHECKPOINT_VPN_HEALTH_IP:-}"
    VPN_HEALTH_PORT="${CHECKPOINT_VPN_HEALTH_PORT:-}"
    VPN_HEALTH_DNS="${CHECKPOINT_VPN_HEALTH_DNS:-}"
    VPN_HEALTH_CMD_OVERRIDE="${CHECKPOINT_VPN_HEALTH_CMD:-}"
    # CheckPoint has no DNS_PROBE readiness gate (removed v0.9.2 — the DNS
    # health probe proves resolution directly). The shared renderer below
    # still expects the variable under set -u; empty = delete the token line.
    VPN_DNS_PROBE=""
    # CheckPoint needs an OTP typed in, so the UI should insist on one.
    ARG_REQUIRED="${ARG_REQUIRED:-true}"
    PROCWATCH_TEMPLATE=/config/procwatch-checkpoint.yaml
    # CHECKPOINT_VPN_DEBUG=1 turns log level up to debug.
    # Default is info so the web UI always shows the connection story.
    _DEFAULT_LOG_LEVEL=info
    [ "${CHECKPOINT_VPN_DEBUG:-0}" = "1" ] && _DEFAULT_LOG_LEVEL=debug

    # The password is deliberately NOT written into snx-rs.conf by default.
    # With a multi-factor login type (vpn_Indeed), a configured password is
    # consumed as the answer to the *first* challenge — which is the OTP — so
    # snx-rs answers the OTP prompt with the AD password, the gateway rejects
    # it, and snxctl exits before the OTP prompt is ever shown. The start
    # script supplies the password interactively at "Domain Password:" instead,
    # matching a known-working snx-rs.conf where password= is commented out.
    #
    # Set CHECKPOINT_VPN_PASSWORD_IN_CONFIG=true for single-factor login types
    # that expect it in the file. base64 there is encoding, not encryption.
    _PASS_B64=""
    if [ "${CHECKPOINT_VPN_PASSWORD_IN_CONFIG:-false}" = "true" ] && [ -n "${CHECKPOINT_VPN_PASSWORD:-}" ]; then
        _PASS_B64=$(printf '%s' "$CHECKPOINT_VPN_PASSWORD" | base64 -w0)
    fi
    umask 077
    cat > /root/.config/snx-rs/snx-rs.conf <<CONF
login-type=${CHECKPOINT_VPN_LOGIN_TYPE:-vpn_Indeed}
user-name=${CHECKPOINT_VPN_USER}
${_PASS_B64:+password=${_PASS_B64}}
server-name=${CHECKPOINT_VPN_SERVER}
ignore-server-cert=${CHECKPOINT_VPN_IGNORE_CERT:-true}
log-level=${CHECKPOINT_VPN_LOG_LEVEL:-${_DEFAULT_LOG_LEVEL}}
tunnel-type=${CHECKPOINT_VPN_TUNNEL_TYPE:-ssl}
${CHECKPOINT_VPN_CLIENT_MODE:+client-mode=${CHECKPOINT_VPN_CLIENT_MODE}}
no-dns=true
CONF
    # drop the blank line left when password= is omitted
    sed -i '/^$/d' /root/.config/snx-rs/snx-rs.conf
    umask 022

    # snx-rs daemon in command mode (snxctl talks to it). With debug on, keep a
    # copy of the daemon's own log next to the session transcript — the useful
    # detail about why a tunnel drops comes from here, not from snxctl.
    # The daemon log is always kept on disk: some failures are only ever
    # reported daemon-side, and the start script tails this file into the web
    # UI when a connect fails.
    : > /run/snx-daemon.log && chmod 600 /run/snx-daemon.log
    echo "snx-rs log-level=${CHECKPOINT_VPN_LOG_LEVEL:-${_DEFAULT_LOG_LEVEL}} -> /run/snx-daemon.log"
    # Lifecycle lives in snx-daemon.sh so the reset/stop ladders can kill and
    # relaunch a stuck daemon locally — the same thing a container restart did
    # by hand, with zero gateway contact and without wiping anything else.
    /opt/vpn/snx-daemon.sh start

    # Gateway contact budget. Persisted under /var/lib/procwatch: the operator
    # recovery for a stuck daemon is `docker compose restart`, and that must
    # NOT also wipe the cooldown protecting the source IP from a deeper block.
    # Set GATEWAY_STATE_FILE='' to disable the governor entirely.
    export GATEWAY_STATE_FILE="${GATEWAY_STATE_FILE-/var/lib/procwatch/state.json}"
    ;;

  forticlient)
    : "${FORTI_VPN_HOST:?FORTI_VPN_HOST required}"
    : "${FORTI_VPN_USER:?FORTI_VPN_USER required}"
    : "${FORTI_VPN_PASSWORD:?FORTI_VPN_PASSWORD required}"
    VPN_IFACE="${FORTI_VPN_IFACE:-ppp0}"
    VPN_HEALTH_IP="${FORTI_VPN_HEALTH_IP:-8.8.8.8}"
    VPN_HEALTH_PORT="${FORTI_VPN_HEALTH_PORT:-}"
    VPN_DNS_PROBE="${FORTI_VPN_DNS_PROBE:-}"
    VPN_HEALTH_DNS="${FORTI_VPN_HEALTH_DNS:-}"
    VPN_HEALTH_CMD_OVERRIDE="${FORTI_VPN_HEALTH_CMD:-}"
    # FortiClient takes no arg: the MFA push is approved on a phone.
    ARG_REQUIRED="${ARG_REQUIRED:-false}"
    PROCWATCH_TEMPLATE=/config/procwatch-forticlient.yaml
    ;;

  *)
    echo "ERROR: VPN_TYPE must be 'checkpoint' or 'forticlient', got: $VPN_TYPE" >&2
    exit 1
    ;;
esac

# ── render runtime configs (templates under /config are never modified) ─────

# Health probe, in order of preference. Many corporate networks filter ICMP
# entirely — a tunnel can carry traffic perfectly while every ping is dropped —
# so ping is the last resort, not the default.
#
#   *_VPN_HEALTH_CMD   full override, any shell command
#   *_VPN_HEALTH_DNS   resolve this name against *_VPN_HEALTH_IP (best: proves
#                      the corporate resolver answers over the tunnel, not just
#                      that a port is open)
#   *_VPN_HEALTH_PORT  TCP connect to *_VPN_HEALTH_IP:port
#   otherwise          ICMP ping
case "$VPN_TYPE" in
  checkpoint)  _HEALTH_IP_VAR=CHECKPOINT_VPN_HEALTH_IP ;;
  forticlient) _HEALTH_IP_VAR=FORTI_VPN_HEALTH_IP ;;
esac
if [ -n "$VPN_HEALTH_CMD_OVERRIDE" ]; then
    VPN_HEALTH_CMD="$VPN_HEALTH_CMD_OVERRIDE"
    echo "health probe: custom command"
elif [ -n "$VPN_HEALTH_DNS" ]; then
    : "${VPN_HEALTH_IP:?${_HEALTH_IP_VAR} required — DNS mode resolves ${VPN_HEALTH_DNS} against this resolver IP}"
    # dns-probe.sh: up to 3 rounds until first OK — a single dropped UDP
    # query on a just-established tunnel must not black out the proxies.
    VPN_HEALTH_CMD="/opt/vpn/dns-probe.sh ${VPN_HEALTH_DNS} ${VPN_HEALTH_IP}"
    echo "health probe: DNS ${VPN_HEALTH_DNS} @ ${VPN_HEALTH_IP} (${DNS_PROBE_ROUNDS:-3} rounds)"
elif [ -n "$VPN_HEALTH_PORT" ]; then
    : "${VPN_HEALTH_IP:?${_HEALTH_IP_VAR} required — TCP mode connects to this IP:port}"
    VPN_HEALTH_CMD="timeout 4 bash -c 'echo > /dev/tcp/${VPN_HEALTH_IP}/${VPN_HEALTH_PORT}'"
    echo "health probe: TCP ${VPN_HEALTH_IP}:${VPN_HEALTH_PORT}"
else
    : "${VPN_HEALTH_IP:?${_HEALTH_IP_VAR} required — set it, or use *_VPN_HEALTH_DNS / *_VPN_HEALTH_PORT / *_VPN_HEALTH_CMD}"
    VPN_HEALTH_CMD="ping -c 1 -W 2 ${VPN_HEALTH_IP}"
    echo "health probe: ICMP ${VPN_HEALTH_IP} — set *_VPN_HEALTH_DNS if ICMP is filtered"
fi

# ProcWatch: iface, health target, and the DNS readiness probe. With no probe
# host configured, drop that probe rather than blocking the link on it.
sed -e "s/__ARG_REQUIRED__/${ARG_REQUIRED}/g" \
    -e "s/__VPN_HEALTH_IP__/${VPN_HEALTH_IP}/g" \
    -e "s/__VPN_IFACE__/${VPN_IFACE}/g" \
    "$PROCWATCH_TEMPLATE" > /run/procwatch.yaml
# The health command is operator-supplied and lands inside a double-quoted YAML
# scalar (twice). Escape \ and " for YAML, then splice it literally — sed/awk
# replacement metacharacters (| & \) must not corrupt the command.
VPN_HEALTH_CMD="$VPN_HEALTH_CMD" python3 -c '
import os, sys
cmd = os.environ["VPN_HEALTH_CMD"].replace("\\", "\\\\").replace("\"", "\\\"")
path = sys.argv[1]
with open(path) as f:
    text = f.read()
with open(path, "w") as f:
    f.write(text.replace("__VPN_HEALTH_CMD__", cmd))
' /run/procwatch.yaml
if [ -n "$VPN_DNS_PROBE" ]; then
    sed -i "s/__VPN_DNS_PROBE__/${VPN_DNS_PROBE}/g" /run/procwatch.yaml
else
    sed -i '/__VPN_DNS_PROBE__/d' /run/procwatch.yaml
    if [ "$VPN_TYPE" = forticlient ]; then
        echo "note: FORTI_VPN_DNS_PROBE unset — skipping the internal-DNS readiness probe"
    fi
fi
export PROCWATCH_CONFIG=/run/procwatch.yaml

# ── MSS clamping on the tunnel ──────────────────────────────────────────────
# The tunnel MTU is smaller than the container's (snx-tun is typically 1350 vs
# eth0 1500), and corporate networks commonly filter the ICMP "fragmentation
# needed" messages that path MTU discovery depends on. When that happens large
# segments vanish silently: handshakes succeed and bulk transfers stall.
# Clamping the MSS on SYN packets leaving the tunnel sidesteps it, and is a
# no-op when PMTU discovery works normally.
#
# The rule is installed before the interface exists — iptables accepts that and
# starts matching once the device appears.
#
#   VPN_MSS_VALUE unset  clamp to path MTU automatically (default)
#   VPN_MSS_VALUE=1310   pin this MSS (tunnel MTU minus 40)
#   VPN_MSS_VALUE=0      disable
if [ "${VPN_MSS_VALUE:-}" = "0" ]; then
    echo "MSS clamp: disabled (VPN_MSS_VALUE=0)"
else
    if [ -n "${VPN_MSS_VALUE:-}" ]; then
        _mss_args=(-j TCPMSS --set-mss "${VPN_MSS_VALUE}")
        _mss_desc="--set-mss ${VPN_MSS_VALUE}"
    else
        _mss_args=(-j TCPMSS --clamp-mss-to-pmtu)
        _mss_desc="--clamp-mss-to-pmtu"
    fi
    if iptables -t mangle -C POSTROUTING -o "$VPN_IFACE" -p tcp --tcp-flags SYN,RST SYN "${_mss_args[@]}" 2>/dev/null \
       || iptables -t mangle -A POSTROUTING -o "$VPN_IFACE" -p tcp --tcp-flags SYN,RST SYN "${_mss_args[@]}" 2>/dev/null; then
        echo "MSS clamp: ${VPN_IFACE} ${_mss_desc}"
    else
        echo "WARNING: could not install MSS clamp on ${VPN_IFACE}" \
             "(needs NET_ADMIN and the xt_TCPMSS module)" >&2
    fi
fi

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

# Default upstream for anything outside the VPN zones.
sed "s/__UPSTREAM_DNS__/${UPSTREAM_DNS:-8.8.8.8}/" /config/dnsmasq.conf > /run/dnsmasq.conf
echo "dns: upstream ${UPSTREAM_DNS:-8.8.8.8}, VPN zones -> ${VPN_DNS_SERVERS:-<unset>}"

# ── resolver ────────────────────────────────────────────────────────────────
# Keep it supervised: once /etc/resolv.conf points at 127.0.0.1, a dead dnsmasq
# means no DNS at all in this container.
(
    set +e
    while true; do
        dnsmasq --conf-file=/run/dnsmasq.conf --keep-in-foreground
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
