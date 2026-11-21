#!/bin/bash
# Point the VPN's zones at the corporate resolvers while the tunnel is up.
# Everything outside those zones keeps going to the default upstream.
#
#   dns-overlay.sh apply   # write the zone servers, reload dnsmasq
#   dns-overlay.sh clear   # drop them again when the tunnel goes away
#
# Exit codes: 0 = success; 2 = usage error (missing/invalid args).
#
# VPN_DNS_SERVERS  corporate resolvers, comma separated
# VPN_DNS_ZONES    zones they are authoritative for, comma separated
#
# dnsmasq re-reads this file on SIGHUP (its main config is not re-read), so
# nothing here requires a restart.
set +e

FILE=/run/dnsmasq-servers.conf

case "${1:-}" in
  apply)
    : > "$FILE"
    IFS=',' read -ra SERVERS <<< "${VPN_DNS_SERVERS:-}"
    IFS=',' read -ra ZONES   <<< "${VPN_DNS_ZONES:-}"
    for s in "${SERVERS[@]}"; do
        s="$(echo "$s" | tr -d '[:space:]')"
        [ -n "$s" ] || continue
        if [ -z "${VPN_DNS_ZONES:-}" ]; then
            echo "server=$s" >> "$FILE"
        else
            for z in "${ZONES[@]}"; do
                z="$(echo "$z" | tr -d '[:space:]')"
                [ -n "$z" ] || continue
                echo "server=/$z/$s" >> "$FILE"
            done
        fi
    done
    [ -s "$FILE" ] && echo "[dns] applied: $(tr '\n' ' ' < "$FILE")"
    ;;
  clear)
    : > "$FILE"
    ;;
  *)
    echo "usage: $0 apply|clear" >&2
    exit 2
    ;;
esac

pkill -HUP dnsmasq 2>/dev/null
exit 0
