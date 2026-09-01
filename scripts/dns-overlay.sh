#!/bin/bash
# Per-VPN dnsmasq server entries. Written to the servers-file, which dnsmasq
# re-reads on SIGHUP (its main config file is not re-read on SIGHUP).
#
#   dns-overlay.sh apply   # render VPN_DNS_SERVERS / VPN_DNS_ZONES
#   dns-overlay.sh clear   # drop them when the tunnel goes away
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
    exit 0
    ;;
esac

pkill -HUP dnsmasq 2>/dev/null
exit 0
